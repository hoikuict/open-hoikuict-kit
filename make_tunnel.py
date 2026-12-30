"""Generate the local tunnel routing file. No API calls or DNS updates."""
import json
import os
from pathlib import Path
from uuid import UUID

from configure import private_file, require, write_new

ROOT = Path(__file__).resolve().parent


def routing(host, tunnel, credentials):
    from hostcheck import hostname
    hostname(host)
    require(not host.endswith((".invalid", ".test", ".example", ".example.org",
                               ".example.com", ".example.net")), "Use a dedicated public DNS name")
    require(str(UUID(tunnel)) == tunnel, "Invalid tunnel ID")
    return (f"tunnel: {tunnel}\ncredentials-file: {json.dumps(str(credentials))}\n"
            "metrics: 127.0.0.1:18185\ningress:\n"
            f"  - hostname: {host}\n    service: http://127.0.0.1:18184\n"
            "  - service: http_status:404\n").encode()


def main():
    os.umask(0o077)
    require(os.geteuid() != 0 and ROOT == Path.home() / "open-hoikuict-kit"
            and ROOT.stat().st_uid == os.geteuid() and not ROOT.stat().st_mode & 0o077,
            "Expected private installation under home")
    import kit
    cred = ROOT / "connector.json"
    config = json.loads(private_file(cred, 8192))
    require(isinstance(config, dict) and all(isinstance(config.get(k), str) and config[k]
            for k in ("AccountTag", "TunnelID", "TunnelSecret")), "Invalid tunnel credential")
    write_new("tunnel.yml", routing(kit.HOST, config["TunnelID"], cred))
    print("Local routes generated. DNS and services unchanged.")


if __name__ == "__main__":
    main()
