"""Camera-free tests of the persistent worker's model residency policy."""
import threading
import pytest
import model_standby

from model_standby import ModelStandby


@pytest.fixture(autouse=True)
def normal_budget(monkeypatch):
    monkeypatch.setattr(model_standby, "_free_mib", lambda: 4096)
    monkeypatch.setattr(model_standby, "_low_battery", lambda: False)


def test_low_battery_skips_speculation_but_never_delays_demand(monkeypatch):
    samples = []
    monkeypatch.setattr(model_standby, "_low_battery", lambda: samples.append(True) or True)
    engine = Engine()
    models = ModelStandby(engine, now=0)
    models.idle(remaining=40, now=20)
    assert models.parked
    for second in range(54, 60):
        models.idle(remaining=60 - second, now=second)
        assert models.require(now=second, speculative=True) == "parked"
    assert not engine.loads and len(samples) == 1
    engine.resume.set()
    assert models.require(now=60) == "warming"
    models._thread.join(1)
    assert models.require(now=61) == "ready"
    assert engine.loads == engine.installs == 1


def test_power_return_allows_prewarm_again(monkeypatch):
    on_low_battery = True
    monkeypatch.setattr(model_standby, "_low_battery", lambda: on_low_battery)
    engine = Engine()
    models = ModelStandby(engine, now=0)
    models.idle(remaining=45, now=15)
    models.idle(remaining=5, now=55)
    assert models._thread is None
    on_low_battery = False
    engine.resume.set()
    models.idle(remaining=5, now=115)
    models._thread.join(1)
    assert models.require(now=116) == "ready"


def test_low_memory_releases_early_does_not_thrash_and_keeps_demand_load(monkeypatch):
    engine = Engine()
    models = ModelStandby(engine, now=0)
    free = 800
    monkeypatch.setattr(model_standby, "_free_mib", lambda: free)
    models.idle(remaining=28, now=1, quiet_owner=True)
    assert models.parked
    free = 1250
    models.idle(remaining=4, now=25)
    assert models._thread is None
    engine.resume.set()
    assert models.require(now=29) == "warming"
    models._thread.join(1)
    assert models.require(now=30) == "ready"
    assert engine.loads == engine.installs == 1
    free = 1800
    models.idle(remaining=28, now=31, quiet_owner=True)
    assert not models.parked


def test_critical_memory_never_creates_loader_and_recovers(monkeypatch):
    engine = Engine()
    models = ModelStandby(engine, now=0)
    monkeypatch.setattr(model_standby, "_free_mib", lambda: 200)
    models.idle(remaining=60, now=2)
    assert models.require(now=10) == "unavailable"
    assert models._thread is None
    monkeypatch.setattr(model_standby, "_free_mib", lambda: 4096)
    engine.resume.set()
    assert models.require(now=26) == "warming"
    models._thread.join(1)
    assert models.require(now=27) == "ready"


class Engine:
    def __init__(self):
        self.home = threading.get_ident()
        self.resume = threading.Event()
        self.can_park = True
        self.failed = False
        self.parked = self.loads = self.installs = 0

    def release_idle_models(self):
        assert threading.get_ident() == self.home
        if self.can_park:
            self.parked += 1
        return self.can_park

    def prepare_idle_models(self):
        self.loads += 1
        assert self.resume.wait(3)
        if self.failed:
            raise RuntimeError("unavailable")
        return ("recognition", "depth")

    def install_idle_models(self, ready):
        assert threading.get_ident() == self.home
        assert ready == ("recognition", "depth")
        self.installs += 1


def test_park_then_prepare_before_idle_only_once():
    engine = Engine()
    models = ModelStandby(engine, now=0)
    models.idle(remaining=56, now=4)
    assert not engine.parked
    engine.can_park = False
    models.idle(remaining=40, now=20)
    assert not models.parked
    engine.can_park = True
    models.idle(remaining=39, now=21)
    assert models.parked and not engine.loads
    models.idle(remaining=5, now=55)
    for _ in range(100):
        assert models.require(now=56) == "warming"
    engine.resume.set()
    models._thread.join(1)
    assert engine.installs == 0
    assert models.require(now=57) == "ready"
    assert engine.parked == engine.loads == engine.installs == 1
    models.idle(remaining=55, now=58)
    assert not models.parked
    models.idle(remaining=55, now=85)
    assert models.parked


def test_stuck_prepare_does_not_spawn_a_second_loader_or_claim_ready():
    engine = Engine()
    models = ModelStandby(engine, now=0)
    models.idle(remaining=60, now=25)
    assert models.require(now=30) == "warming"
    assert models.require(now=42) == "unavailable"
    assert models.require(now=105) == "unavailable"
    engine.resume.set()
    models._thread.join(1)
    assert models.require(now=106) == "ready"
    assert engine.loads == 1


def test_failed_reload_keeps_models_parked_and_uses_retry_backoff():
    engine = Engine()
    engine.failed = True
    engine.resume.set()
    models = ModelStandby(engine, now=0)
    models.idle(remaining=60, now=30)
    models.require(now=31)
    models._thread.join(1)
    assert models.require(now=32) == "unavailable"
    assert models.parked and not engine.installs
    assert models.require(now=33) == "unavailable"
    assert engine.loads == 1
    engine.failed = False
    models.require(now=51)
    models._thread.join(1)
    assert models.require(now=52) == "ready"
    assert engine.loads == 2 and engine.installs == 1


def test_no_churn_close_to_idle_or_under_sustained_quiet_owner_checks():
    engine = Engine()
    models = ModelStandby(engine, now=0)
    for now in range(60):
        models.idle(remaining=9, now=now)
    assert not engine.parked
    models.idle(remaining=60, now=100, quiet_owner=True)
    assert not engine.parked
    models.idle(remaining=60, now=110, quiet_owner=False)
    assert models.parked


def test_short_timeout_still_parks_during_continuous_input():
    engine = Engine()
    models = ModelStandby(engine, now=0)
    for now in range(60):
        models.idle(remaining=15, now=now)
    assert models.parked and engine.parked == 1
    assert not engine.loads


def test_bad_prepared_model_cannot_make_worker_ready_or_trigger_a_retry_loop(monkeypatch):
    reports = []
    engine = Engine()
    engine.resume.set()
    models = ModelStandby(engine, now=0, report=reports.append)
    models.idle(remaining=45, now=15)
    assert models.require(now=16) == "warming"
    models._thread.join(1)

    def fail(ready):
        raise RuntimeError("incomplete model pair")

    monkeypatch.setattr(engine, "install_idle_models", fail)
    for now in range(17, 28):
        assert models.require(now=now) == "unavailable"
    assert models.parked and engine.loads == 1
    assert reports == ["ready", "parked", "warming", "unavailable"]
