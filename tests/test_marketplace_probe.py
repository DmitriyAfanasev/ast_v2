import json
from types import SimpleNamespace

import pytest
from app.providers import marketplace_probe as probe


@pytest.mark.parametrize("site", ["drom", "auto_ru"])
def test_probe_opens_page_and_parses(monkeypatch, capsys, site):
    host, url, _ = probe.SITES[site]
    closed = []

    class Driver:
        current_url = url
        title = "Поиск автомобилей"
        page_source = "<html></html>"

        def set_page_load_timeout(self, timeout):
            pass

        def get(self, address):
            assert address == url

        def execute_cdp_cmd(self, name, params):
            return {"frameTree": {"frame": {"id": "main"}}}

        def get_log(self, name):
            event = {
                "method": "Network.responseReceived",
                "params": {"type": "Document", "frameId": "main", "response": {"status": 200}},
            }
            return [{"message": json.dumps({"message": event})}]

        def quit(self):
            closed.append(True)

    monkeypatch.setattr(
        probe,
        "get_settings",
        lambda: SimpleNamespace(avito_browser_headless=True, avito_browser_executable_path=None),
    )
    monkeypatch.setattr(probe.shutil, "which", lambda _: None)
    monkeypatch.setattr(probe, "Service", lambda **_: None)
    monkeypatch.setattr(probe.webdriver, "Chrome", lambda **_: Driver())
    monkeypatch.setattr(probe, "parse_drom_html", lambda *a, **k: [])
    monkeypatch.setattr(probe, "parse_auto_ru_html", lambda *a, **k: [])
    assert probe.run_probe(site) == 0
    assert "HTTP основного документа: [200]" in capsys.readouterr().out
    assert closed == [True]
    assert host in url


def test_probe_rejects_wrong_host(capsys):
    assert probe.run_probe("drom", "https://example.com/") == 1
    assert "Недопустимый адрес" in capsys.readouterr().err
