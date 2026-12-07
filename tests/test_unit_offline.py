"""Offline unit tests for security controls, rate limiting, and streaming parity."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.responses import Response

from src.auth.jwt import create_access_token, create_refresh_token
from src.auth.routes import RefreshRequest, RegisterRequest, refresh
from src.config.settings import Settings, get_settings
from src.middleware.rate_limiter import RateLimiterMiddleware


@pytest.fixture(autouse=True)
def _mock_env(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon-key")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-role-key")
    monkeypatch.setenv("JWT_SECRET", "a" * 32)
    monkeypatch.setenv("GROQ_API_KEY", "groq-key")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_jwt_secret_min_length(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "short-secret")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)

    monkeypatch.setenv("JWT_SECRET", "x" * 32)
    s = Settings(_env_file=None)
    assert len(s.JWT_SECRET) == 32


def test_register_password_min_length():
    with pytest.raises(ValidationError):
        RegisterRequest(email="user@example.com", password="short")

    req = RegisterRequest(email="user@example.com", password="validpassword")
    assert req.password == "validpassword"


def test_rate_limiter_window_math():
    limiter = RateLimiterMiddleware(app=lambda scope, receive, send: None)
    window: list[float] = []

    allowed1, retry1 = limiter._check_limit(window, limit=2, now=100.0)
    allowed2, retry2 = limiter._check_limit(window, limit=2, now=110.0)
    allowed3, retry3 = limiter._check_limit(window, limit=2, now=120.0)

    assert allowed1 is True and retry1 == 0
    assert allowed2 is True and retry2 == 0
    assert allowed3 is False and retry3 > 0

    # After 60s window expires for first request, next request is allowed
    allowed4, retry4 = limiter._check_limit(window, limit=2, now=161.0)
    assert allowed4 is True and retry4 == 0


def test_rate_limiter_dispatch_sets_user_id_and_enforces_limits(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_STANDARD", "3")
    monkeypatch.setenv("RATE_LIMIT_AI", "1")
    get_settings.cache_clear()

    limiter = RateLimiterMiddleware(app=lambda scope, receive, send: None)
    token = create_access_token("user-123", "u@example.com")

    def make_req(path: str, method: str = "GET", headers: dict | None = None):
        return SimpleNamespace(
            url=SimpleNamespace(path=path),
            method=method,
            headers=headers or {},
            state=SimpleNamespace(),
        )

    async def ok_next(_req):
        return Response(content="ok", status_code=200)

    async def run():
        # Unauthenticated passes through without setting user_id
        unauth_req = make_req("/api/v1/auth/login", "POST")
        resp = await limiter.dispatch(unauth_req, ok_next)
        assert resp.status_code == 200
        assert getattr(unauth_req.state, "user_id", None) is None

        # Authenticated AI POST sets request.state.user_id and enforces AI limit=1
        headers = {"Authorization": f"Bearer {token}"}
        ai_req1 = make_req("/api/v1/conversations/abc/messages", "POST", headers)
        resp1 = await limiter.dispatch(ai_req1, ok_next)
        assert resp1.status_code == 200
        assert ai_req1.state.user_id == "user-123"

        ai_req2 = make_req("/api/v1/conversations/abc/messages/stream", "POST", headers)
        resp2 = await limiter.dispatch(ai_req2, ok_next)
        assert resp2.status_code == 429
        assert "Retry-After" in resp2.headers

    asyncio.run(run())


def test_refresh_rotation_atomicity_blocks_concurrent_reuse(monkeypatch):
    import src.auth.routes as auth_routes

    token = create_refresh_token("user-123")

    class FakeQuery:
        def __init__(self, table_name):
            self.table_name = table_name
            self.op = None
            self.filters = {}

        def select(self, *_args, **_kwargs):
            self.op = "select"
            return self

        def update(self, *_args, **_kwargs):
            self.op = "update"
            return self

        def eq(self, k, v):
            self.filters[k] = v
            return self

        def execute(self):
            if self.table_name == "refresh_tokens" and self.op == "select":
                return SimpleNamespace(data=[{"id": "rt-1", "is_revoked": False}])
            if self.table_name == "refresh_tokens" and self.op == "update":
                # Simulate concurrent request having just revoked the row (0 rows matched is_revoked=False)
                assert self.filters.get("is_revoked") is False
                return SimpleNamespace(data=[])
            return SimpleNamespace(data=[])

    class FakeDB:
        def table(self, name):
            return FakeQuery(name)

    monkeypatch.setattr(auth_routes, "get_supabase", lambda: FakeDB())

    with pytest.raises(HTTPException) as exc:
        asyncio.run(refresh(RefreshRequest(refresh_token=token)))
    assert exc.value.status_code == 401


def test_streaming_cost_parity_and_events_termination(monkeypatch):
    import src.llm.token_counter as tc
    monkeypatch.setattr(tc, "_get_encoding", lambda: SimpleNamespace(encode=lambda text: text.split()))
    import src.messages.routes as msg_routes
    from src.auth.dependencies import CurrentUser

    saved_messages = []
    logged_costs = []

    monkeypatch.setattr(
        msg_routes,
        "get_conversation",
        lambda cid, uid: ({"id": cid, "user_id": uid, "model": "llama-3.1-8b-instant", "system_prompt": None}, []),
    )
    monkeypatch.setattr(msg_routes, "_save_message", lambda cid, role, content, **extra: saved_messages.append((role, content, extra)) or {})
    monkeypatch.setattr(msg_routes, "_get_message_count", lambda cid: 2)
    monkeypatch.setattr(msg_routes, "_get_conversation_messages", lambda cid: [{"role": "user", "content": "hi"}])

    def spy_log_cost(in_t, out_t, model):
        cost = msg_routes.log_cost.__wrapped__(in_t, out_t, model) if hasattr(msg_routes.log_cost, "__wrapped__") else 0.00001
        logged_costs.append((in_t, out_t, model, cost))
        return cost

    monkeypatch.setattr(msg_routes, "log_cost", spy_log_cost)

    class FakeLLM:
        async def generate_stream(self, _ctx, _model):
            yield {"type": "delta", "content": "Hello"}
            yield {"type": "finish", "finish_reason": "stop", "usage": {"input_tokens": 12, "output_tokens": 5}}

    monkeypatch.setattr(msg_routes, "get_llm_client", lambda _p: FakeLLM())

    class FakeReq:
        async def is_disconnected(self):
            return False

    async def run():
        resp = await msg_routes.stream(
            "conv-1",
            msg_routes.SendMessageRequest(content="Hi"),
            FakeReq(),
            CurrentUser(id="u-1", email="u@example.com"),
        )
        chunks = [c async for c in resp.body_iterator]
        assert any("message_stop" in c for c in chunks)
        assert len(logged_costs) == 1
        assert logged_costs[0][:3] == (12, 5, "llama-3.1-8b-instant")
        assistant_saves = [s for s in saved_messages if s[0] == "assistant"]
        assert len(assistant_saves) == 1
        meta = assistant_saves[0][2]["metadata"]
        assert meta["input_tokens"] == 12
        assert "cost_usd" in meta

        # Test /events breaks when conversation is deleted (message count drops)
        counts = iter([2, 1])
        monkeypatch.setattr(msg_routes, "_get_message_count", lambda _cid: next(counts))
        ev_resp = await msg_routes.events("conv-1", FakeReq(), CurrentUser(id="u-1", email="u@example.com"))
        ev_chunks = [c async for c in ev_resp.body_iterator]
        assert ev_chunks == []

    asyncio.run(run())
