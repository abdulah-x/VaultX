"""What the API loads when it starts, and what it says about the parts it does
not load until they are used: the import guard, the check for broken optional
libraries, the advisor's chain and the password hash used for unknown accounts."""
import asyncio
import json
import os
import subprocess
import sys
import threading

import pytest

import main as app_main
from core import auth as core_auth
from core import optional_deps
from core.optional_deps import find_broken, require_installed

from tests.conftest import APP_DIR, BACKEND_DIR
from tests.support import PASSWORD, assert_error, assert_money, days_ago, holding, login, price_point, set_price

# Libraries only a few routes need. Importing them costs every API process
# about two seconds and close to 100 MB.
HEAVY = ("langchain_core", "langchain_google_genai", "langsmith", "grpc", "pandas", "scipy")


def in_a_fresh_process(code: str, *args: str) -> str:
    """Run Python code the way the server is started: nothing imported yet."""
    result = subprocess.run(
        [sys.executable, "-c", code, *args], cwd=str(BACKEND_DIR), capture_output=True, text=True, timeout=120,
        env=dict(os.environ, PYTHONPATH=str(APP_DIR)),
    )
    assert result.returncode == 0, result.stderr[-3000:]
    return result.stdout.strip().splitlines()[-1]


# ── The import guard ────────────────────────────────────────────────────────

@pytest.mark.parametrize("module", ["main", "worker"])
def test_starting_up_does_not_load_the_heavy_optional_libraries(module):
    loaded, placeholder_hash = json.loads(in_a_fresh_process(
        f"import json, sys, {module}\nfrom core import auth\n"
        "print(json.dumps([sorted(sys.modules), auth._dummy_password_hash]))"
    ))

    assert module in loaded and "services.binance.client" in loaded  # it really started
    assert [name for name in HEAVY if name in loaded] == []
    assert placeholder_hash is None  # a quarter of a second of bcrypt


def test_the_features_that_load_them_later_are_reported_available(client):
    health = client.get("/health").json()
    info = client.get("/api/info").json()

    features = health["components"]["advanced_features"]
    assert all(feature["available"] for feature in features.values()), features
    assert set(app_main._LAZY_FEATURES) <= set(features)
    assert health["summary"]["available_features"] == health["summary"]["total_features"] == len(features)
    assert all(info["features"].values()) and set(info["features"]) == {"core_api", *features}
    assert "chat" in info["endpoints"]["advanced"]["advisor"]


# ── A missing or broken library is still reported ───────────────────────────

BLOCKED_IMPORT = """
import sys
from importlib.machinery import PathFinder

class Missing:
    def find_spec(self, name, path=None, target=None):
        if name.partition(".")[0] == sys.argv[1]:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)

sys.meta_path.insert(0, Missing())
import json, main
print(json.dumps(main._FEATURES))
"""


@pytest.mark.slow  # two fresh processes; the rest of this file covers the parts
@pytest.mark.parametrize("library, lost", [
    ("langchain_google_genai", {"advisor"}),
    ("scipy", {"advisor", "portfolio_analytics", "strategy"}),
])
def test_a_library_that_is_not_installed_drops_its_features_at_start_up(library, lost):
    features = json.loads(in_a_fresh_process(BLOCKED_IMPORT, library))

    assert {name for name, available in features.items() if not available} == lost


def test_a_package_that_is_not_installed_is_named_like_a_failed_import():
    require_installed("pandas", "google.api_core")  # installed: nothing happens

    with pytest.raises(ModuleNotFoundError, match="No module named 'no_such_package'"):
        require_installed("pandas", "no_such_package")
    with pytest.raises(ModuleNotFoundError):
        require_installed("no_such_package.inner")


@pytest.fixture
def broken_libraries(tmp_path, monkeypatch):
    """Two packages that are installed but do not work: one raises when it is
    imported (as a mismatched numpy ABI does), one ends the interpreter."""
    (tmp_path / "raises_on_import.py").write_text(
        "print('noise on stdout')\nraise ImportError('numpy.core.multiarray failed to import')\n"
    )
    (tmp_path / "crashes_on_import.py").write_text("import os\nos._exit(77)\n")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))


def test_the_check_finds_a_library_that_is_installed_but_does_not_load(broken_libraries):
    assert find_broken({"good": ("json", "decimal"), "bad": ("json", "raises_on_import")}) == {
        "bad": "raises_on_import: ImportError: numpy.core.multiarray failed to import",
    }
    # Whatever comes after the crash was not checked, and is not blamed for it.
    assert find_broken({"first": ("json",), "bad": ("crashes_on_import",), "later": ("decimal",)}) == {
        "bad": "crashes_on_import: ImportError: the interpreter crashed (exit code 77)",
    }


def test_a_check_that_could_not_run_reports_nothing(monkeypatch):
    def no_child(*args, **kwargs):
        raise OSError("cannot fork")

    monkeypatch.setattr(optional_deps.subprocess, "run", no_child)

    assert find_broken({"feature": ("no_such_package",)}) == {}


def test_the_installed_libraries_load():
    assert find_broken({name: modules for name, (_label, modules) in app_main._LAZY_FEATURES.items()}) == {}


def test_a_broken_library_turns_health_degraded(client, monkeypatch, caplog):
    monkeypatch.setattr(app_main, "_FEATURES", dict(app_main._FEATURES))
    monkeypatch.setitem(
        app_main._LAZY_FEATURES, "advisor", ("Portfolio Advisor routes", ("no_such_package",)),
    )

    app_main._check_lazy_features()

    health = client.get("/health")
    assert health.status_code == 200 and health.json()["status"] == "degraded"
    features = health.json()["components"]["advanced_features"]
    assert features["advisor"] == {"available": False, "status": "unavailable"}
    assert [name for name, feature in features.items() if not feature["available"]] == ["advisor"]
    info = client.get("/api/info").json()
    assert info["status"] == "degraded" and info["features"]["advisor"] is False
    assert "Portfolio Advisor routes import failed" in caplog.text


# ── The advisor's chain ─────────────────────────────────────────────────────

def test_the_advisor_is_built_on_a_worker_thread_once(monkeypatch):
    """Importing LangChain takes a second or two: never on the event loop."""
    from services.ai.client import GeminiClientManager

    manager = GeminiClientManager()
    built_on = []

    class Answer:
        content = "You hold 1 BTC."

    class Chain:
        async def ainvoke(self, inputs):
            assert inputs == {"context": "1 BTC", "question": "What do I hold?"}
            return Answer()

    def build():
        built_on.append(threading.current_thread())
        manager._chain = Chain()
        return manager._chain

    monkeypatch.setattr(manager, "_get_chain", build)

    async def ask_twice():
        return [await manager.generate("1 BTC", "What do I hold?") for _ in range(2)]

    assert asyncio.run(ask_twice()) == ["You hold 1 BTC."] * 2
    assert len(built_on) == 1 and built_on[0] is not threading.main_thread()


def test_the_real_chain_can_be_built_and_needs_a_key(monkeypatch):
    """Builds the prompt and the model client; nothing is sent anywhere."""
    from services.ai.client import GeminiClientManager

    manager = GeminiClientManager()
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY is not configured"):
        manager._get_chain()

    monkeypatch.setattr(manager, "api_key", "not-a-real-key")
    chain = manager._get_chain()

    assert manager._get_chain() is chain
    prompt = chain.steps[0].invoke({"context": "1 BTC", "question": "What do I hold?"}).to_string()
    assert "<portfolio_context>\n1 BTC\n</portfolio_context>" in prompt and "What do I hold?" in prompt


def test_only_transient_gemini_errors_are_retried():
    from google.api_core import exceptions as google_errors

    from services.ai.client import _is_transient_gemini_error

    for error in (
        google_errors.ResourceExhausted("quota"), google_errors.ServiceUnavailable("busy"),
        google_errors.DeadlineExceeded("slow"), google_errors.InternalServerError("oops"),
    ):
        assert _is_transient_gemini_error(error)
    for error in (RuntimeError("no key"), google_errors.PermissionDenied("bad key"), google_errors.InvalidArgument("?")):
        assert not _is_transient_gemini_error(error)


# ── The hash an unknown account is checked against ──────────────────────────

@pytest.fixture
def bcrypt_work(monkeypatch):
    """Counts the bcrypt operations: [hashes made, passwords verified]."""
    work = {"hash": 0, "verify": []}
    context = core_auth.pwd_context

    class Counting:
        def hash(self, secret):
            work["hash"] += 1
            return context.hash(secret)

        def verify(self, secret, hashed):
            work["verify"].append(hashed)
            return context.verify(secret, hashed)

    monkeypatch.setattr(core_auth, "pwd_context", Counting())
    return work


def test_an_unknown_account_costs_one_password_verification_like_a_known_one(client, user, bcrypt_work):
    core_auth.dummy_password_hash()  # made after start-up, before the first login
    bcrypt_work["hash"] = 0

    assert_error(client.post("/api/auth/login", json={"username": "nobody", "password": PASSWORD}), 401, "AUTH_ERROR")
    unknown = list(bcrypt_work["verify"])
    bcrypt_work["verify"].clear()
    assert_error(login(client, user, password="Wrong-Password-1"), 401, "AUTH_ERROR")
    known = list(bcrypt_work["verify"])

    assert len(unknown) == len(known) == 1 and bcrypt_work["hash"] == 0
    # The same algorithm and cost factor, or the two would take different times.
    assert unknown[0].split("$")[1:3] == known[0].split("$")[1:3]


def test_the_placeholder_hash_is_made_once_however_many_ask_first(monkeypatch, bcrypt_work):
    monkeypatch.setattr(core_auth, "_dummy_password_hash", None)
    start = threading.Barrier(8)
    answers = []

    def ask():
        start.wait()
        answers.append(core_auth.dummy_password_hash())

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert bcrypt_work["hash"] == 1 and len(answers) == 8 and len(set(answers)) == 1


def test_the_placeholder_hash_is_made_right_after_start_up(client):
    for thread in threading.enumerate():  # the application under test has started
        if thread.name == "finish-startup":
            thread.join(60)
    assert core_auth._dummy_password_hash is not None


# ── The routes behind the lazily loaded libraries still compute ─────────────

def test_the_routes_that_load_pandas_and_scipy_on_first_use(client, db, user):
    """Eight daily closes: BTC rises and falls but gains, ETH only loses."""
    btc = ["100", "104", "102", "107", "105", "110", "108", "200"]
    eth = ["50", "49", "48.5", "47", "46.8", "45", "44.5", "44"]
    for symbol, closes in (("BTC", btc), ("ETH", eth)):
        holding(db, user, symbol, "1", "50")
        set_price(db, symbol, closes[-1])
        for age, close in zip(range(8, 0, -1), closes):
            price_point(db, symbol, close, days_ago(age))

    def get(path):
        response = client.get(path, headers=user.headers)
        assert response.status_code == 200, response.text
        return response.json()

    optimized = get("/api/portfolio/optimize")
    assert optimized["based_on_days"] == 7 and optimized["low_confidence"] is True
    # All of it in the one asset that gained: the best return for its risk.
    assert {symbol: round(float(w), 3) for symbol, w in optimized["optimal_weights"].items()} == {"BTC": 1, "ETH": 0}
    assert float(optimized["optimal_sharpe"]) >= float(optimized["current_sharpe"])

    # 50 USD on the first day at 100 and 50 USD seven days later at 200: 0.75 BTC, worth 150.
    backtest = get("/api/strategy/dca-backtest?symbol=BTC&contribution=50&frequency=weekly")
    assert backtest["based_on_days"] == 8
    assert_money(backtest["dca"]["total_invested"], "100")
    assert_money(backtest["dca"]["final_value"], "150")
    assert_money(backtest["lump_sum"]["final_value"], "200")  # 100 USD at 100 on the first day

    presets = get("/api/strategy/dca-presets?contribution=50")["assets"]
    assert {entry["symbol"]: len(entry["presets"]) for entry in presets} == {"BTC": 4, "ETH": 4}

    from services.ai.context import build_portfolio_context

    context, symbols = build_portfolio_context(db, user.id)
    assert set(symbols) == {"BTC", "ETH"} and "Based on 7 days of price history" in context
