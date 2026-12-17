"""Tests for Prometheus metrics module."""

from unittest.mock import MagicMock, patch

import pytest


class TestMetricsDisabled:
    """Tests when metrics are disabled (default)."""

    def test_record_functions_are_noop_when_not_initialized(self):
        """Metric recording functions should silently do nothing when not initialized."""
        from utils.metrics import (
            record_agent_steps,
            record_circuit_breaker_failure,
            record_circuit_breaker_state,
            record_http_request,
            record_llm_call,
            record_websocket_connect,
            record_websocket_disconnect,
        )

        # None of these should raise
        record_http_request("GET", "/api/chat", 200, 0.5)
        record_websocket_connect("chat")
        record_websocket_disconnect("chat")
        record_llm_call("llama3.2", "chat", 1.5)
        record_agent_steps(3)
        record_circuit_breaker_state("ollama_llm", "closed")
        record_circuit_breaker_failure("ollama_llm")

    def test_setup_metrics_skips_when_disabled(self):
        """setup_metrics should do nothing when METRICS_ENABLED=false."""
        from utils.metrics import setup_metrics

        mock_app = MagicMock()

        with patch("utils.metrics.settings") as mock_settings:
            mock_settings.metrics_enabled = False
            setup_metrics(mock_app)

        # No middleware should be added
        mock_app.add_middleware.assert_not_called()


class TestMetricsEnabled:
    """Tests when metrics are enabled."""

    def test_init_metrics_creates_collectors(self):
        """_init_metrics should create Prometheus collectors."""
        import utils.metrics as metrics_module

        # Reset state
        metrics_module._metrics_initialized = False

        with patch.dict("sys.modules", {"prometheus_client": MagicMock()}):
            metrics_module._init_metrics()

        assert metrics_module._metrics_initialized is True
        assert metrics_module._http_requests_total is not None
        assert metrics_module._http_request_duration_seconds is not None
        assert metrics_module._websocket_connections is not None
        assert metrics_module._llm_call_duration_seconds is not None
        assert metrics_module._agent_steps_total is not None
        assert metrics_module._circuit_breaker_state is not None
        assert metrics_module._circuit_breaker_failures_total is not None

        # Cleanup
        metrics_module._metrics_initialized = False
        metrics_module._http_requests_total = None
        metrics_module._http_request_duration_seconds = None
        metrics_module._websocket_connections = None
        metrics_module._llm_call_duration_seconds = None
        metrics_module._agent_steps_total = None
        metrics_module._circuit_breaker_state = None
        metrics_module._circuit_breaker_failures_total = None

    def test_init_metrics_handles_missing_prometheus_client(self):
        """_init_metrics should handle missing prometheus_client gracefully."""
        import utils.metrics as metrics_module

        metrics_module._metrics_initialized = False

        with patch.dict("sys.modules", {"prometheus_client": None}):
            # Force ImportError by removing the module
            import sys
            saved = sys.modules.get("prometheus_client")
            sys.modules["prometheus_client"] = None
            try:
                metrics_module._init_metrics()
            finally:
                if saved is not None:
                    sys.modules["prometheus_client"] = saved
                else:
                    sys.modules.pop("prometheus_client", None)

        # Should remain uninitialized
        assert metrics_module._metrics_initialized is False

    def test_record_http_request_when_initialized(self):
        """record_http_request should call Prometheus counter/histogram."""
        import utils.metrics as metrics_module

        mock_counter = MagicMock()
        mock_histogram = MagicMock()

        metrics_module._metrics_initialized = True
        metrics_module._http_requests_total = mock_counter
        metrics_module._http_request_duration_seconds = mock_histogram

        try:
            metrics_module.record_http_request("GET", "/api/chat", 200, 0.123)

            mock_counter.labels.assert_called_once_with(
                method="GET", endpoint="/api/chat", status_code=200
            )
            mock_counter.labels().inc.assert_called_once()

            mock_histogram.labels.assert_called_once_with(
                method="GET", endpoint="/api/chat"
            )
            mock_histogram.labels().observe.assert_called_once_with(0.123)
        finally:
            metrics_module._metrics_initialized = False
            metrics_module._http_requests_total = None
            metrics_module._http_request_duration_seconds = None

    def test_record_websocket_connect_disconnect(self):
        """WebSocket gauge should inc on connect and dec on disconnect."""
        import utils.metrics as metrics_module

        mock_gauge = MagicMock()

        metrics_module._metrics_initialized = True
        metrics_module._websocket_connections = mock_gauge

        try:
            metrics_module.record_websocket_connect("chat")
            mock_gauge.labels.assert_called_with(type="chat")
            mock_gauge.labels().inc.assert_called_once()

            metrics_module.record_websocket_disconnect("satellite")
            mock_gauge.labels.assert_called_with(type="satellite")
            mock_gauge.labels().dec.assert_called_once()
        finally:
            metrics_module._metrics_initialized = False
            metrics_module._websocket_connections = None

    def test_record_circuit_breaker_state_mapping(self):
        """Circuit breaker state should map to numeric values."""
        import utils.metrics as metrics_module

        mock_gauge = MagicMock()

        metrics_module._metrics_initialized = True
        metrics_module._circuit_breaker_state = mock_gauge

        try:
            metrics_module.record_circuit_breaker_state("ollama_llm", "closed")
            mock_gauge.labels().set.assert_called_with(0)

            metrics_module.record_circuit_breaker_state("ollama_llm", "open")
            mock_gauge.labels().set.assert_called_with(1)

            metrics_module.record_circuit_breaker_state("ollama_llm", "half_open")
            mock_gauge.labels().set.assert_called_with(2)
        finally:
            metrics_module._metrics_initialized = False
            metrics_module._circuit_breaker_state = None


class TestCircuitBreakerMetricsIntegration:
    """Test that circuit breaker records metrics on state transitions."""

    async def test_circuit_breaker_records_failure_metric(self):
        """CircuitBreaker.record_failure should call metrics."""
        from utils.circuit_breaker import CircuitBreaker

        breaker = CircuitBreaker(name="test", failure_threshold=3)

        with patch("utils.metrics.record_circuit_breaker_failure") as mock_record:
            await breaker.record_failure()
            mock_record.assert_called_once_with("test")

    async def test_circuit_breaker_records_state_on_open(self):
        """CircuitBreaker should record state metric when transitioning to OPEN."""
        from utils.circuit_breaker import CircuitBreaker

        breaker = CircuitBreaker(name="test", failure_threshold=2)

        with patch("utils.metrics.record_circuit_breaker_state") as mock_state:
            await breaker.record_failure()
            await breaker.record_failure()  # Should trigger OPEN
            mock_state.assert_called_with("test", "open")

    async def test_circuit_breaker_records_state_on_closed(self):
        """CircuitBreaker should record state metric when recovering to CLOSED."""
        from utils.circuit_breaker import CircuitBreaker

        breaker = CircuitBreaker(name="test", failure_threshold=1, recovery_timeout=0.0)

        with patch("utils.metrics.record_circuit_breaker_state") as mock_state:
            await breaker.record_failure()  # -> OPEN
            await breaker.allow_request()   # -> HALF_OPEN (recovery_timeout=0)
            await breaker.record_success()  # -> CLOSED
            mock_state.assert_called_with("test", "closed")


class TestEveryCollectorIsReachable:
    """A collector assigned in _init_metrics must reach module scope.

    `_init_metrics` assigns its collectors to module-level names, which only
    works if each name is also listed in one of the function's `global`
    declarations. Miss that and the assignment silently creates a LOCAL — the
    module attribute stays None (or never exists), and the recorder that reads
    it raises. Callers wrap recorders in try/except so metrics can never break
    a request path, so the counter is simply dead and nothing says so.

    That happened to `renfield_llm_response_truncated_total`: the WARNING it
    accompanies was logged for days while the metric an alert reads recorded
    nothing. Enumerating the collectors from the source rather than by hand is
    what keeps the next one from repeating it.
    """

    @staticmethod
    def _collectors_assigned_in_init():
        import ast
        import inspect

        import utils.metrics as metrics_module

        tree = ast.parse(inspect.getsource(metrics_module))
        init = next(
            n for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "_init_metrics"
        )
        names = set()
        for node in ast.walk(init):
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
                continue
            func = node.value.func
            factory = getattr(func, "id", None) or getattr(func, "attr", None)
            if factory not in ("Counter", "Gauge", "Histogram", "Summary"):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.startswith("_"):
                    names.add(target.id)
        return names

    def test_no_collector_is_stranded_in_local_scope(self):
        import utils.metrics as metrics_module

        assigned = self._collectors_assigned_in_init()
        assert assigned, "found no collectors — the AST scan is broken, not the module"

        metrics_module._metrics_initialized = False
        try:
            with patch.dict("sys.modules", {"prometheus_client": MagicMock()}):
                metrics_module._init_metrics()

            stranded = [
                name for name in sorted(assigned)
                if getattr(metrics_module, name, None) is None
            ]
            assert not stranded, (
                f"assigned in _init_metrics but still None at module scope: "
                f"{stranded} — add each to a `global` declaration in _init_metrics "
                f"and give it a module-level `= None`"
            )
        finally:
            metrics_module._metrics_initialized = False
            for name in assigned:
                setattr(metrics_module, name, None)

    def test_every_collector_has_a_module_level_declaration(self):
        """Without `<name> = None` at module scope the recorder raises NameError
        rather than the AttributeError a None would give — same dead counter,
        noisier failure."""
        import ast
        import inspect

        import utils.metrics as metrics_module

        tree = ast.parse(inspect.getsource(metrics_module))
        declared = {
            t.id
            for node in tree.body
            if isinstance(node, ast.Assign)
            for t in node.targets
            if isinstance(t, ast.Name)
        }
        missing = sorted(self._collectors_assigned_in_init() - declared)
        assert not missing, f"no module-level declaration for: {missing}"


class TestNormalizeEndpoint:
    """Cardinality guard: per-resource path segments collapse to {id} so the
    endpoint label can't explode into one time series per document/session."""

    def test_numeric_and_uuid_segments_collapse(self):
        from utils.metrics import normalize_endpoint

        assert normalize_endpoint("/api/knowledge/documents/123") == \
            "/api/knowledge/documents/{id}"
        assert normalize_endpoint(
            "/api/meetings/0f8b2c1a-1234-4abc-9def-001122334455/segments"
        ) == "/api/meetings/{id}/segments"
        assert normalize_endpoint("/api/chat/deadbeefdeadbeefdeadbeef/branch/42") == \
            "/api/chat/{id}/branch/{id}"

    def test_literal_segments_survive(self):
        from utils.metrics import normalize_endpoint

        assert normalize_endpoint("/api/mcp/status") == "/api/mcp/status"
        assert normalize_endpoint("/health") == "/health"
        # Short hex-looking words stay literal (only >=16 hex chars collapse)
        assert normalize_endpoint("/api/atoms/facade") == "/api/atoms/facade"


class TestRoutingAndEmbeddingCounters:
    """renfield_router_fallback_total / renfield_embedding_errors_total."""

    def test_noop_when_not_initialized(self):
        from utils.metrics import record_embedding_error, record_router_fallback

        record_router_fallback("error")
        record_embedding_error("qwen3-embedding:4b")

    def test_router_fallback_labels_reason(self):
        import utils.metrics as metrics_module

        counter = MagicMock()
        metrics_module._metrics_initialized = True
        metrics_module._router_fallback_total = counter
        try:
            metrics_module.record_router_fallback("timeout")
            counter.labels.assert_called_once_with(reason="timeout")
            counter.labels().inc.assert_called_once()
        finally:
            metrics_module._metrics_initialized = False
            metrics_module._router_fallback_total = None

    def test_embedding_error_labels_model(self):
        import utils.metrics as metrics_module

        counter = MagicMock()
        metrics_module._metrics_initialized = True
        metrics_module._embedding_errors_total = counter
        try:
            metrics_module.record_embedding_error("qwen3-embedding:4b")
            counter.labels.assert_called_once_with(model="qwen3-embedding:4b")
            counter.labels().inc.assert_called_once()
        finally:
            metrics_module._metrics_initialized = False
            metrics_module._embedding_errors_total = None

    def test_init_metrics_registers_the_counters(self):
        """The #1109 lesson: a counter whose global was never declared stays
        None after init and every record call dies in the except."""
        import utils.metrics as metrics_module

        metrics_module._metrics_initialized = False
        with patch("prometheus_client.Counter") as counter_cls, patch(
            "prometheus_client.Gauge"
        ), patch("prometheus_client.Histogram"):
            counter_cls.side_effect = lambda *a, **k: MagicMock(name=a[0])
            metrics_module._init_metrics()
            try:
                names = {c.args[0] for c in counter_cls.call_args_list}
                assert "renfield_router_fallback_total" in names
                assert "renfield_embedding_errors_total" in names
                assert metrics_module._router_fallback_total is not None
                assert metrics_module._embedding_errors_total is not None
            finally:
                metrics_module._metrics_initialized = False



class TestAgentSchemaRepairCounter:
    """renfield_agent_schema_repairs_total (#1381)."""

    def test_noop_when_not_initialized(self):
        from utils.metrics import record_agent_schema_repair

        record_agent_schema_repair("answer_without_action")

    def test_labels_kind(self):
        import utils.metrics as metrics_module

        counter = MagicMock()
        metrics_module._metrics_initialized = True
        metrics_module._agent_schema_repairs_total = counter
        try:
            metrics_module.record_agent_schema_repair("answer_without_action")
            counter.labels.assert_called_once_with(kind="answer_without_action")
            counter.labels().inc.assert_called_once()
        finally:
            metrics_module._metrics_initialized = False
            metrics_module._agent_schema_repairs_total = None

    def test_prime_exports_zero_series_for_every_kind(self, monkeypatch):
        import utils.metrics as metrics_module

        counter = MagicMock()
        monkeypatch.setattr(metrics_module, "_agent_schema_repairs_total", counter)
        metrics_module._prime_agent_schema_repairs()
        assert [c.kwargs for c in counter.labels.call_args_list] == [
            {"kind": k} for k in metrics_module.AGENT_SCHEMA_REPAIR_KINDS
        ]
        counter.labels.return_value.inc.assert_not_called()

    def test_kinds_match_the_agent_call_sites(self):
        """A kind the loop records but nobody primes is the blind spot again."""
        import re
        from pathlib import Path

        import utils.metrics as metrics_module

        src = (Path(__file__).resolve().parents[2] / "src/backend/services/agent_service.py").read_text()
        recorded = set(re.findall(r'_record_schema_repair\("([a-z_]+)"\)', src))
        assert recorded == set(metrics_module.AGENT_SCHEMA_REPAIR_KINDS)


class TestAgentOutcomeCounter:
    """renfield_agent_outcome_total is primed with every outcome (#1381)."""

    def test_prime_exports_zero_series_for_every_outcome(self, monkeypatch):
        import utils.metrics as metrics_module

        counter = MagicMock()
        monkeypatch.setattr(metrics_module, "_agent_outcome_total", counter)
        metrics_module._prime_agent_outcome()
        assert [c.kwargs for c in counter.labels.call_args_list] == [
            {"outcome": o} for o in metrics_module.AGENT_OUTCOMES
        ]
        counter.labels.return_value.inc.assert_not_called()

    def test_setup_primes_the_outcome_counter(self, monkeypatch):
        """Priming is wired into startup, not only defined."""
        import utils.metrics as metrics_module

        calls = []
        monkeypatch.setattr(metrics_module.settings, "metrics_enabled", True)
        monkeypatch.setattr(metrics_module, "_init_metrics", lambda: None)
        monkeypatch.setattr(metrics_module, "_metrics_initialized", True)
        # EVERY other primer, not a list of them: the metrics are not built here
        # (`_init_metrics` is stubbed), so a primer added later and missing
        # from a list fails on None -- unless an earlier test built them.
        for name in [n for n in vars(metrics_module) if n.startswith("_prime_")]:
            monkeypatch.setattr(metrics_module, name, lambda: None)
        monkeypatch.setattr(
            metrics_module, "_prime_agent_outcome", lambda: calls.append("outcome"),
        )
        metrics_module.setup_metrics(MagicMock())
        assert calls == ["outcome"]

    def test_outcomes_match_the_agent_exit_paths(self):
        """Every outcome the loop can record is primed, and nothing else.

        Read from the AST, not the text: a regex over the source would also
        match the docstrings that NAME the outcomes.
        """
        import ast
        from pathlib import Path

        import utils.metrics as metrics_module

        src = (Path(__file__).resolve().parents[2]
               / "src/backend/services/agent_service.py").read_text()
        recorded: set[str] = set()
        for node in ast.walk(ast.parse(src)):
            # context.outcome = "..."  and  outcome = "..." (_record_turn_metrics)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                for target in node.targets:
                    name = (target.attr if isinstance(target, ast.Attribute)
                            else getattr(target, "id", None))
                    if name == "outcome" and isinstance(node.value.value, str):
                        recorded.add(node.value.value)
            # _build_summary_answer(..., trigger="...") -> summary_<trigger>
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "_build_summary_answer"):
                for kw in node.keywords:
                    if kw.arg == "trigger" and isinstance(kw.value, ast.Constant):
                        recorded.add(f"summary_{kw.value.value}")
        assert recorded == set(metrics_module.AGENT_OUTCOMES)


class TestVoiceEmptyTurnCounter:
    """renfield_voice_empty_turn_total (#1386)."""

    def test_noop_when_not_initialized(self):
        from utils.metrics import record_voice_empty_turn

        record_voice_empty_turn("satellite", "vad_floor")

    def test_labels_source_and_kind(self):
        import utils.metrics as metrics_module

        counter = MagicMock()
        metrics_module._metrics_initialized = True
        metrics_module._voice_empty_turn_total = counter
        try:
            metrics_module.record_voice_empty_turn("satellite", "vad_floor")
            counter.labels.assert_called_once_with(source="satellite", kind="vad_floor")
            counter.labels().inc.assert_called_once()
        finally:
            metrics_module._metrics_initialized = False
            metrics_module._voice_empty_turn_total = None

    def test_prime_exports_every_source_and_kind(self, monkeypatch):
        import utils.metrics as metrics_module

        counter = MagicMock()
        monkeypatch.setattr(metrics_module, "_voice_empty_turn_total", counter)
        metrics_module._prime_voice_empty_turn()
        primed = {(c.kwargs["source"], c.kwargs["kind"]) for c in counter.labels.call_args_list}
        assert primed == {
            (s, k)
            for s in metrics_module.VOICE_EMPTY_TURN_SOURCES
            for k in metrics_module.VOICE_EMPTY_TURN_KINDS
        }
        counter.labels.return_value.inc.assert_not_called()

    def test_handlers_use_only_primed_sources(self):
        import re
        from pathlib import Path

        import utils.metrics as metrics_module

        ws = Path(__file__).resolve().parents[2] / "src/backend/ha_glue/api/websocket"
        sources = set()
        for name in ("satellite_handler.py", "device_handler.py"):
            sources |= set(re.findall(r'source="([a-z_]+)"', (ws / name).read_text()))
        assert sources == set(metrics_module.VOICE_EMPTY_TURN_SOURCES)


class TestTruncationSeriesPriming:
    """A labelled counter emits nothing until first use — prime the agent's."""

    def test_prime_exports_zero_series_for_every_call_type(self, monkeypatch):
        import utils.metrics as metrics_module

        mock_counter = MagicMock()
        monkeypatch.setattr(metrics_module, "_llm_response_truncated_total", mock_counter)
        monkeypatch.setattr("utils.llm_client.default_agent_model", lambda: "qwen3.6")

        metrics_module._prime_llm_response_truncated()

        calls = [c.kwargs for c in mock_counter.labels.call_args_list]
        assert calls == [
            {"model": "qwen3.6", "call_type": ct}
            for ct in metrics_module.LLM_TRUNCATION_CALL_TYPES
        ]
        # .labels() alone — never .inc(): a primed series must read 0.
        mock_counter.labels.return_value.inc.assert_not_called()

    def test_prime_without_a_model_is_a_noop(self, monkeypatch):
        import utils.metrics as metrics_module

        mock_counter = MagicMock()
        monkeypatch.setattr(metrics_module, "_llm_response_truncated_total", mock_counter)
        monkeypatch.setattr("utils.llm_client.default_agent_model", lambda: "")

        metrics_module._prime_llm_response_truncated()
        mock_counter.labels.assert_not_called()

    def test_call_types_match_the_agent_call_sites(self):
        """Priming a call type the loop never records (or missing one it does)
        leaves exactly the blind spot this exists to close."""
        import re
        from pathlib import Path

        import utils.metrics as metrics_module

        src = (Path(__file__).resolve().parents[2] / "src/backend/services/agent_service.py").read_text()
        recorded = set(re.findall(r'_warn_if_truncated\([^)]*"(agent_[a-z]+)"', src))
        assert recorded == set(metrics_module.LLM_TRUNCATION_CALL_TYPES)

    def test_prime_real_counter_reads_zero(self):
        """End to end against prometheus_client: the series exists at 0."""
        prometheus_client = pytest.importorskip("prometheus_client")

        registry = prometheus_client.CollectorRegistry()
        counter = prometheus_client.Counter(
            "t_truncated_total", "t", ["model", "call_type"], registry=registry
        )
        counter.labels(model="m", call_type="agent_summary")
        assert registry.get_sample_value(
            "t_truncated_total", {"model": "m", "call_type": "agent_summary"}
        ) == 0.0
