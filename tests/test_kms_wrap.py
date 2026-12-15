"""Имитация Vault Transit без сети и действующих ключей."""
import base64
import json
from pathlib import Path

import pytest

from mailarchiver import kms_wrap as kms
from mailarchiver.errors import StorageError, ValidationError


@pytest.fixture
def vault(monkeypatch):
    monkeypatch.setenv("VAULT_ADDR", "https://vault.example.test:8200")
    monkeypatch.setenv("VAULT_TOKEN", "test-token")
    monkeypatch.delenv("VAULT_CACERT", raising=False)
    state = {"status": 200, "calls": [], "key": b"k"*32}

    class Server:
        def __init__(self, host, port, context, timeout):
            assert host == "vault.example.test" and port == 8200 and context.check_hostname

        def request(self, method, path, body, headers):
            assert method == "POST" and headers["X-Vault-Token"] == "test-token"
            state["calls"].append((path, body))
            payload = json.loads(body)
            self.result = {}
            if path == "/v1/transit/datakey/plaintext/mail":
                assert payload == {"bits": 256}
                self.result = {"plaintext": base64.b64encode(b"k"*32).decode(), "ciphertext": "vault:v1:QQ=="}
            elif path == "/v1/transit/decrypt/mail":
                assert payload["ciphertext"] in ("vault:v1:QQ==", "vault:v2:Qg==")
                self.result = {"plaintext": base64.b64encode(state["key"]).decode()}
            else:
                assert path == "/v1/transit/rewrap/mail" and payload == {"ciphertext": "vault:v1:QQ=="}
                self.result = {"ciphertext": "vault:v2:Qg=="}

        def getresponse(self):
            self.status = state["status"]
            return self

        def read(self, limit):
            return json.dumps({"data": self.result}).encode()

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    monkeypatch.setattr(kms.http.client, "HTTPSConnection", Server)
    return state


def test_transit_export_verify_rewrap_restore(services, vault, tmp_path):
    svc = services
    svc.set_rt("storage", "encrypt", True)
    svc.apply_runtime_settings(generate_key=True, strict=True)
    client = kms.Transit("mail")
    secret = Path(svc.cfg.secret_key_path).read_bytes()
    storage = Path(svc.storage_key_path()).read_bytes()
    path = tmp_path / "bundle"
    info = kms.export(svc.cfg, client, path)
    assert info["storage_id"] == svc.store.cipher.key_id_hex
    assert kms.verify(path, client, svc.cfg)["matched_active"]
    assert not path.stat().st_mode & 0o077
    old = path.read_bytes()
    for key in (secret, storage, base64.b64encode(vault["key"]), b"test-token"):
        assert key.strip() not in old and all(key.strip() not in body for _, body in vault["calls"])
    rotated = tmp_path / "new"
    assert kms.rewrap(path, client, rotated) == info
    assert old == path.read_bytes() and json.loads(rotated.read_bytes())["wrapped"] == "vault:v2:Qg=="
    target = tmp_path / "out"
    assert kms.restore(rotated, client, target) == info
    assert (target / "secret.key").read_bytes() == secret and (target / "storage.key").read_bytes() == storage
    with pytest.raises(StorageError):
        kms.restore(rotated, client, target)
    with pytest.raises(ValidationError):
        kms.rewrap(path, client, rotated)


def test_tamper_and_failed_readback_never_publish(services, vault, tmp_path):
    client = kms.Transit("mail")
    path = tmp_path / "bundle"
    vault["key"] = b"y"*32
    with pytest.raises(StorageError):
        kms.export(services.cfg, client, path)
    assert not path.exists() and not list(tmp_path.glob(".vault-*"))
    vault["key"] = b"k"*32
    kms.export(services.cfg, client, path)
    data = json.loads(path.read_bytes())
    with pytest.raises(ValidationError):
        kms.verify(path, kms.Transit("wrong"))
    data["payload"] = base64.b64encode(b"broken").decode()
    path.write_text(json.dumps(data))
    with pytest.raises(StorageError):
        kms.restore(path, client, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_no_redirect_secrets_or_data_directory(services, vault, tmp_path, capsys):
    args = ["--key", "mail", "export", "--to"]
    assert kms.main(args + [str(Path(services.cfg.data_dir) / "bad")]) == 1 and not vault["calls"]
    path = tmp_path / "new"
    vault["status"] = 307
    assert kms.main(args + [str(path)]) == 1
    assert len(vault["calls"]) == 1 and not path.exists()
    assert "test-token" not in capsys.readouterr().err
    vault["status"] = 200
    assert kms.main(args + [str(path)]) == 0
    assert kms.main(["--key", "mail", "verify", str(path), "--match-active"]) == 0


@pytest.mark.parametrize("url", ["http://vault.invalid", "https://a@b", "https://a/path", "https://v/?q=1"])
def test_reject_untrusted_addresses(vault, monkeypatch, url):
    monkeypatch.setenv("VAULT_ADDR", url)
    with pytest.raises(ValidationError):
        kms.Transit("mail")
    assert not vault["calls"]
