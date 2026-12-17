# shellcheck shell=bash
#
# The plugin half of the migration gate (#1742), shared by
# bin/deploy-production.sh (k8s) and bin/update-compose-instance.sh (compose).
# Sourced, never executed. Both scripts must judge the same way, so the
# judgement lives here once; each script only fetches the two outputs.
#
# A plugin with tables brings its own Alembic chain with its own version
# table. The core gate compares the core head in the built image with the
# running database; this does the same per plugin chain:
#
#   1. plugin_gate_read_image "<output of: python -m utils.plugin_migrations describe>"
#      (run IN THE NEW IMAGE, no database). Sets PLUGIN_GATE_TABLES to the
#      version tables to look up -- empty when no plugin has a chain.
#   2. plugin_gate_compare "<output of the revision probe>" <0|1 migrate>
#      (the probe reads those tables in the LIVE database). Sets
#      PLUGIN_GATE_PENDING=1 when a chain is behind and --migrate covers it.
#
# Both return 0 = go on, 1 = do not roll out, with the reason in
# PLUGIN_GATE_REASON. They print what they found.
#
# The same rule as the core gate: when the situation is unclear, nothing is
# rolled out. No closing line, a plugin that does not load in the image, a
# chain whose scripts cannot be read, a table the probe did not answer for --
# each is a refusal, never a pass. Bash 3.2 compatible (macOS): no arrays of
# arrays, no mapfile, no associative arrays.

PLUGIN_GATE_REASON=""
PLUGIN_GATE_TABLES=""
PLUGIN_GATE_PENDING=0
_PLUGIN_GATE_CHAINS=""

# 🛑 No `producer | grep -q` and no `... | head -1` in here: both callers run
# under `set -o pipefail`, and a reader that stops early leaves the writer with
# a closed pipe (exit 141) -- which would read as "not found" and turn a
# finding into a refusal, or the reverse. Here-strings and readers that consume
# everything instead.
#
# The value of key=... in one line of key=value words.
_plugin_gate_field() {
  awk -v key="$2" '{ for (i = 1; i <= NF; i++) if (index($i, key "=") == 1) { print substr($i, length(key) + 2); exit } }' <<< "$1"
}
# The first line of $1 that matches the pattern $2 ("" when none).
_plugin_gate_first() { grep -m1 -- "$2" <<< "$1" || true; }
# Number of entries in a comma-separated list ("" -> 0).
_plugin_gate_count() { tr ',' '\n' <<< "$1" | grep -c . || true; }
# 0 when $2 is an entry of the comma-separated list $1.
_plugin_gate_in_list() { [[ ",$1," == *",$2,"* ]]; }

plugin_gate_read_image() {
  local out="$1" line id
  PLUGIN_GATE_REASON="" PLUGIN_GATE_TABLES="" PLUGIN_GATE_PENDING=0 _PLUGIN_GATE_CHAINS=""

  if ! grep -q '^RENFIELD_PLUGIN_DESCRIBE_OK ' <<< "$out"; then
    # An image built before plugin chains existed has no such module -- and
    # therefore no plugin that could have registered a chain. That is a
    # finding, not a doubt.
    if grep -q "No module named 'utils.plugin_migrations'" <<< "$out"; then
      echo "  Plugins: this image predates plugin chains (no utils.plugin_migrations) — nothing to check."
      return 0
    fi
    tail -5 <<< "$out" >&2
    PLUGIN_GATE_REASON="The plugin chains of the image cannot be determined (no closing line from 'plugin_migrations describe'). When in doubt, NOTHING is rolled out."
    return 1
  fi

  line="$(_plugin_gate_first "$out" '^RENFIELD_PLUGIN_LOAD_FAILED ')"
  if [[ -n "$line" ]]; then
    PLUGIN_GATE_REASON="A plugin the instance loads does not load in the image: $(_plugin_gate_field "$line" spec) ($(_plugin_gate_field "$line" error)). Whether it has a migration chain is therefore UNKNOWN. Nothing is rolled out."
    return 1
  fi
  line="$(_plugin_gate_first "$out" '^RENFIELD_PLUGIN_UI .* ok=0')"
  if [[ -n "$line" ]]; then
    PLUGIN_GATE_REASON="The page of plugin '$(_plugin_gate_field "$line" id)' is broken in the image: $(_plugin_gate_field "$line" error). Build the plugin's UI before building the image."
    return 1
  fi
  line="$(_plugin_gate_first "$out" '^RENFIELD_PLUGIN_CHAIN_FAILED ')"
  if [[ -n "$line" ]]; then
    PLUGIN_GATE_REASON="The migration chain of plugin '$(_plugin_gate_field "$line" id)' cannot be read in the image: $(_plugin_gate_field "$line" error)."
    return 1
  fi

  _PLUGIN_GATE_CHAINS="$(grep '^RENFIELD_PLUGIN_CHAIN ' <<< "$out" || true)"
  if [[ -z "$_PLUGIN_GATE_CHAINS" ]]; then
    echo "  Plugins: no plugin with a migration chain — nothing to check."
    return 0
  fi
  while IFS= read -r line; do
    id="$(_plugin_gate_field "$line" id)"
    local table heads
    table="$(_plugin_gate_field "$line" table)"
    heads="$(_plugin_gate_field "$line" heads)"
    if ! [[ "$table" =~ ^[a-z_][a-z0-9_]{0,62}$ ]]; then
      PLUGIN_GATE_REASON="Plugin '$id' names an unusable version table ('$table')."
      return 1
    fi
    if [[ "$(_plugin_gate_count "$heads")" -gt 1 ]]; then
      PLUGIN_GATE_REASON="Several Alembic heads in the chain of plugin '$id' (forked chain): $heads. Merge first, then roll out."
      return 1
    fi
    PLUGIN_GATE_TABLES="$PLUGIN_GATE_TABLES${PLUGIN_GATE_TABLES:+ }$table"
  done <<< "$_PLUGIN_GATE_CHAINS"
  return 0
}

plugin_gate_compare() {
  local db_out="$1" do_migrate="$2" line id table head known db_line revs
  PLUGIN_GATE_REASON="" PLUGIN_GATE_PENDING=0
  [[ -n "$_PLUGIN_GATE_CHAINS" ]] || return 0

  if ! grep -q '^RENFIELD_PLUGIN_DB_OK ' <<< "$db_out"; then
    tail -5 <<< "$db_out" >&2
    PLUGIN_GATE_REASON="The plugin revisions in the database cannot be determined (the probe did not finish). When in doubt, NOTHING is rolled out."
    return 1
  fi

  while IFS= read -r line; do
    id="$(_plugin_gate_field "$line" id)"
    table="$(_plugin_gate_field "$line" table)"
    head="$(_plugin_gate_field "$line" heads)"
    known="$(_plugin_gate_field "$line" known)"
    db_line="$(_plugin_gate_first "$db_out" "^RENFIELD_PLUGIN_DB table=$table ")"
    if [[ -z "$db_line" ]]; then
      PLUGIN_GATE_REASON="The database probe did not answer for $table (plugin '$id'). When in doubt, NOTHING is rolled out."
      return 1
    fi
    revs="$(_plugin_gate_field "$db_line" revs)"
    echo "  Plugin $id  head in the image: ${head:-<none>}   database ($table): ${revs:-<not applied>}"

    if [[ -z "$head" ]]; then
      echo "    OK: the chain has no revision."
    elif [[ "$revs" == "$head" ]]; then
      echo "    OK: at $head — no migration pending."
    elif [[ "$(_plugin_gate_count "$revs")" -gt 1 ]]; then
      PLUGIN_GATE_REASON="Database revision of plugin '$id' unclear ($revs in $table — forked version table). Not rolling out."
      return 1
    elif [[ -z "$revs" ]] || _plugin_gate_in_list "$known" "$revs"; then
      # Never applied, or at a revision that lies in the image's chain: BEHIND.
      if [[ "$do_migrate" == 1 ]]; then
        echo "    BEHIND (${revs:-not applied} → $head) — --migrate is set, the plugin chain is upgraded before the rollout."
        PLUGIN_GATE_PENDING=1
      else
        PLUGIN_GATE_REASON="$(printf "The tables of plugin '%s' are BEHIND the image — without --migrate its routes fail on every query.\n       Plugin head in the image: %s\n       In the database (%s):  %s\n       → add --migrate (the plugin chain then runs after the core chain, BEFORE the rollout)." "$id" "$head" "$table" "${revs:-not applied}")"
        return 1
      fi
    else
      # Permitted like the core's rollback case, but not kept quiet.
      echo "    WARNING: the database carries $revs for plugin '$id' — a revision this image does not know (head: $head)." >&2
      echo "             This is a ROLLBACK to an older plugin. Permitted as long as the extra columns are nullable — check." >&2
    fi
  done <<< "$_PLUGIN_GATE_CHAINS"
  return 0
}
