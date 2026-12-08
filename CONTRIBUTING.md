# Contributing to Renfield

Thank you for your interest in contributing to Renfield! This guide will help you get started.

## Getting Started

### Prerequisites

- Docker & Docker Compose
- Python 3.11+ (for backend development)
- Node.js 20+ (for frontend development)
- At least 16 GB RAM (32 GB recommended)

### Development Setup

1. **Clone the repository**
   ```bash
   git clone https://github.com/ebongard/renfield.git
   cd renfield
   ```

2. **Configure environment**
   ```bash
   cp .env.example .env
   # Edit .env with your settings (Ollama URL, model names, etc.)
   ```

3. **Create secrets and stage the backend build context**
   ```bash
   bin/generate-secrets.sh      # creates secrets/* (compose refuses to start without them)
   bin/stage-backend-build.sh   # stages src/satellite/ + data/wakeword-models/ into src/backend/
   ```
   Re-run `bin/stage-backend-build.sh` before a backend rebuild after changing either source.

4. **Start the stack**
   ```bash
   # Mac development
   docker compose -f docker-compose.dev.yml up -d

   # Standard
   docker compose up -d

   # Add --profile ollama to either command to run Ollama in a container
   # (otherwise point OLLAMA_URL in .env at an external instance)
   ```

5. **Download an LLM model**
   ```bash
   docker exec -it renfield-ollama ollama pull qwen3:8b
   ```

6. **Access the app**
   - Frontend: http://localhost:3000
   - API docs: http://localhost:8000/docs

## Code Style

### Backend (Python)

- **Linter/Formatter:** [ruff](https://docs.astral.sh/ruff/) — configured in `pyproject.toml`
- Run `make lint-backend` to check, `make format-backend` to auto-fix
- Follow existing patterns in the codebase

### Frontend (React/TypeScript)

- **Linter:** ESLint — configured in `src/frontend/.eslintrc.cjs`
- **Styling:** Tailwind CSS with `dark:` variants for dark mode
- **i18n:** All user-facing strings via `react-i18next` (add to both `de.json` and `en.json`, and to `it.json` / `fr.json` where the neighbouring keys exist)

## Testing

Every code change should include matching tests.

```bash
make test                    # all tests
make test-backend            # backend tests (pytest)
make test-frontend-react     # frontend tests (Vitest + RTL)
make test-coverage           # with coverage report
```

The backend test database is **real PostgreSQL**, never sqlite. Without
`RENFIELD_TEST_PG_URL` the `database` tests skip instead of passing on a
substitute. `bin/run-backend-tests.sh <root> [pytest args]` (run inside the
backend container) derives that URL for a dedicated test database
(`renfield_test`, or a throwaway `renfield_test_<name>` with
`RENFIELD_TEST_DB_SUFFIX=<name>`) and sets the pytest options; see its header.
Backend lint runs `ruff` on the host via `bin/lint-backend.sh` (`make lint-backend`).

### Test markers

| Marker | Description |
|--------|-------------|
| `@pytest.mark.unit` | Unit tests (fast, no external deps) |
| `@pytest.mark.database` | Tests that need PostgreSQL |
| `@pytest.mark.integration` | Integration tests |
| `@pytest.mark.e2e` | End-to-end tests |

### Where to put tests

| Change | Test file |
|--------|-----------|
| New API endpoint | `tests/backend/test_<route>.py` |
| New service | `tests/backend/test_services.py` or `tests/backend/test_<service>.py` |
| Database model | `tests/backend/test_models.py` |
| React component | `tests/frontend/react/` |

## Pull Request Process

1. **Create a feature branch** from `main`:
   ```bash
   git checkout -b feat/your-feature
   ```

2. **Make your changes** — follow the code style and include tests.

3. **Run linting and tests locally:**
   ```bash
   make lint && make test
   ```

4. **Create a pull request** with a clear description:
   - What does this change?
   - Why is it needed?
   - How can it be tested?

5. **PR review** — maintainers will review your code. Please be patient and responsive to feedback.

### Commit Message Format

```
type(scope): short description (#issue)

Longer description if needed.
```

**Types:** `feat`, `fix`, `docs`, `refactor`, `test`, `chore`

**Examples:**
- `feat(agent): add tool timeout configuration (#42)`
- `fix(satellite): handle reconnection after network loss (#15)`
- `docs(readme): add satellite hardware guide`

### Documentation and internal details

Every commit brings its documentation with it: update the docs that describe
what you changed in the same commit or the one right after it.

The documentation is public, the deployment it describes is not. Before you
commit, run:

```bash
bin/anonymize_docs.py          # report internal details in the docs
bin/anonymize_docs.py --fix    # replace them with neutral values
```

It maps `192.168.x.y` into the documentation address ranges and
`/Users/<name>/` to `~/`. Names of your own deployment (hosts, cluster,
accounts) go into `bin/docs_anonymize_map.private` — copy
`bin/docs_anonymize_map.private.example`; the file is gitignored. Code,
manifests, changelogs and `CLAUDE.md` are out of scope. A line that must keep
a matching value carries the marker `anonymize-ok`.

To run it on every commit, call `bin/anonymize_docs.py --staged --fix` from a
`pre-commit` hook: it fixes the staged docs and stages them again, and stops
the commit when a file also has unstaged changes.

## Issue Labels

| Label | Description |
|-------|-------------|
| `good-first-issue` | Great for newcomers |
| `help-wanted` | Looking for contributors |
| `bug` | Something isn't working |
| `enhancement` | New feature or improvement |
| `documentation` | Documentation improvements |
| `backend` | Python/FastAPI changes |
| `frontend` | React/TypeScript changes |
| `satellite` | Raspberry Pi satellite code |
| `mcp` | MCP server integrations |
| `agent-loop` | ReAct agent system |

## Adding a New Integration

All external integrations run via MCP servers. To add one:

1. Deploy an MCP server for the service (HTTP/SSE or stdio transport)
2. Add the server to `config/mcp_servers.yaml`
3. Tools are auto-discovered as `mcp.<server>.<tool>` intents — no code changes needed

See [.claude/skills/add-integration/SKILL.md](.claude/skills/add-integration/SKILL.md) and its [YAML field reference](.claude/skills/add-integration/references/yaml-fields.md) for the full schema and examples.

## Project Structure

```
renfield/
├── src/
│   ├── backend/          # Python FastAPI backend
│   │   ├── api/          # Routes and WebSocket handlers
│   │   ├── services/     # Business logic
│   │   ├── ha_glue/      # Smart-home, media, presence, satellite glue
│   │   ├── models/       # SQLAlchemy models
│   │   ├── workers/      # Document, PDF-split, meeting workers
│   │   ├── alembic/      # Database migrations
│   │   └── utils/        # Config, helpers, hooks
│   ├── frontend/         # React 18 + TypeScript + Vite
│   │   └── src/
│   │       ├── components/
│   │       ├── pages/
│   │       └── i18n/     # Translations (de, en, it, fr)
│   └── satellite/        # Raspberry Pi satellite code
├── voice-server/         # Shared STT/TTS/speaker service
├── config/               # MCP servers + agent roles (YAML), monitoring
├── k8s/                  # Kubernetes manifests
├── bin/                  # Dev, test, deploy scripts
├── tests/                # All tests
├── docs/                 # Documentation
└── docker-compose*.yml   # Docker Compose variants
```

## Questions?

- Open a [GitHub Discussion](https://github.com/ebongard/renfield/discussions) for questions
- Check existing [Issues](https://github.com/ebongard/renfield/issues) before creating new ones
- Read the [documentation](docs/) for detailed guides

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
