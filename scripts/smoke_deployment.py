#!/usr/bin/env python3
"""Real Telegram installers, MCP, admin UI, retained SQLite and gate (offline)."""
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
LABEL = "com.switchboard.addon.state"
CLIENT = """
import asyncio,json,sys,time
from pathlib import Path
import httpx
from fastmcp import Client
from telegram_service.app import get_service
p=json.load(sys.stdin)
url=p["url"]
token=Path("/run/addon-secrets/admintoken").read_text().strip()
store=get_service().store
if p.get("seed"):
    # The closed receiver gate prevents any requests using this fake bot.
    assert not Path("/data/receiver.enabled").exists()
    store.add_bot("101","fixturebot","Fixture","fake-token")
    row=store.add_chat_alias("fixture","101","123","Fixture","private")
    store.set_inbox_enabled("fixture",row["binding_id"],True)
    store.record_update("101",1,None,{"chat_id":"123","sender_id":"123",
        "chat_type":"private","message_id":1,"message_date":int(time.time()),"text":"offline"})
async def main():
    async with httpx.AsyncClient(timeout=10) as http:
        for path in ("/internal/ui/","/internal/ui/api/status"):
            for headers in ({},{"Authorization":"Bearer invalid"}):
                assert (await http.get(url+path,headers=headers)).status_code==401
        headers={"Authorization":"Bearer "+token}
        html=await http.get(url+"/internal/ui/",headers=headers)
        assert html.status_code==200 and "Telegram" in html.text and token not in html.text
        status=(await http.get(url+"/internal/ui/api/status",headers=headers)).json()
        assert status["bots"]==status["chat_aliases"]==int(p["retained"])
    async with Client(url+"/mcp/",timeout=15) as client:
        tools={t.name for t in await client.list_tools()}
        assert tools=={"list_chat_aliases","telegram_send","telegram_send_choices",
            "telegram_inbox_read","telegram_inbox_ack","telegram_inbox_add_webhook",
            "telegram_inbox_list_webhooks","telegram_inbox_remove_webhook"}
        result=await client.call_tool("list_chat_aliases",{})
        assert not result.is_error
        data=result.structured_content or json.loads(result.content[0].text)
        assert [x["alias"] for x in data["chat_aliases"]]==(["fixture"] if p["retained"] else [])
        if p["retained"]:
            assert store.bot_token("101")=="fake-token"
            result=await client.call_tool("telegram_inbox_read",{"chat_alias":"fixture"})
            data=result.structured_content or json.loads(result.content[0].text)
            assert not result.is_error and len(data["items"])==1
            assert data["receiver"]["state"]=="disabled"
asyncio.run(main())
"""


def run(*args, env=None, data=None, fail=False):
    p = subprocess.run([str(x) for x in args], cwd=ROOT, env=env, input=data,
                       text=True, capture_output=True, timeout=600)
    if bool(p.returncode) != fail:
        print(p.stderr)
        raise RuntimeError(f"{Path(args[0]).name} exit {p.returncode}, expected failure={fail}")
    return p.stdout.strip()


def containers(name, state):
    return run("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={name}",
               "--filter", f"label={LABEL}={state}").split()


def deploy(name, state, network, standalone=False, fail=False):
    env = os.environ | {"SWITCHBOARD_ADDON_INSTANCE_NAME": name,
                        "SWITCHBOARD_ADDON_STATE_DIR": str(state),
                        "SWITCHBOARD_NETWORK": network,
                        "HOST_UID": str(os.getuid()), "HOST_GID": str(os.getgid())}
    run(ROOT / ("install_standalone.sh" if standalone else "install_addon.sh"), env=env, fail=fail)


def check(name, state, network, *, standalone=False, retained=False, seed=False):
    container, = containers(name, state)
    row, = json.loads(run("docker", "inspect", container))
    assert row["State"]["Health"]["Status"] == "healthy"
    assert row["Config"]["User"] == f"{os.getuid()}:{os.getgid()}"
    assert row["Config"]["Labels"]["com.docker.compose.service"] == name
    host = row["HostConfig"]
    assert host["ReadonlyRootfs"] and not host["Privileged"] and host["CapDrop"] == ["ALL"]
    assert "no-new-privileges:true" in host["SecurityOpt"]
    mounts = {m["Destination"]: m for m in row["Mounts"] if m["Type"] != "tmpfs"}
    assert len(mounts) == 3
    assert mounts["/data"]["Source"] == str(state / "database") and mounts["/data"]["RW"]
    for secret in ("encryptionkey","admintoken"):
        m = mounts["/run/addon-secrets/" + secret]
        assert m["Source"] == str(state / "secrets" / secret) and not m["RW"]
    assert name in row["NetworkSettings"]["Networks"][network]["Aliases"]
    ports = row["NetworkSettings"]["Ports"]
    if standalone:
        assert ports["8781/tcp"] == [{"HostIp":"127.0.0.1","HostPort":"8781"}]
    else:
        assert not any(ports.values())
    run("docker", "exec", "-i", container, "python", "-c", CLIENT,
        data=json.dumps(dict(url=f"http://{name}:8781",retained=retained,seed=seed)))


def main():
    assert os.environ.get("SWITCHBOARD_TEST_DEPLOYMENT_DOCKER") == "1"
    assert os.getuid() > 0 and os.getgid() > 0
    assert not run("docker","ps","-aq") and not run("docker","volume","ls","-q")
    name = "telegramci" + uuid4().hex[:8]
    local = name + "s"
    network, local_network = name + "net", local + "net"
    with tempfile.TemporaryDirectory(prefix="telegram-deploy-") as directory:
        state, standalone = Path(directory) / name, Path(directory) / local
        run("docker","network","create",network)
        try:
            deploy(name,state,network)
            assert not (state / "database/receiver.enabled").exists()
            check(name,state,network)
            check(name,state,network,retained=True,seed=True)
            keys = {n:(state / "secrets" / n).read_bytes() for n in ("encryptionkey","admintoken")}
            run("docker","stop",*containers(name,state))
            deploy(name,state,network)
            check(name,state,network,retained=True)
            assert all((state / "secrets" / n).read_bytes()==v for n,v in keys.items())
            assert not (state / "database/receiver.enabled").exists()
            print("PASS 8 MCP tools, private UI auth, retained encrypted bot, alias, inbox and closed receiver gate",flush=True)

            run("docker","stop",*containers(name,state))
            for path in (state / "secrets/encryptionkey",state / "secrets/admintoken",
                         state / "database/telegram.sqlite3"):
                backup = path.with_suffix(".saved")
                path.rename(backup)
                deploy(name,state,network,fail=True)
                assert not path.exists()
                backup.rename(path)
            # A different valid key must fail startup, not silently invalidate
            # credentials. The failed deployment must retain the database.
            key = state / "secrets/encryptionkey"
            wrong_key = base64.urlsafe_b64encode(os.urandom(32)) + b"\n"
            key.write_bytes(wrong_key)
            deploy(name,state,network,fail=True)
            failed, = containers(name,state)
            logs = subprocess.check_output(["docker","logs",failed],stderr=subprocess.STDOUT,text=True)
            assert "Stored Telegram bot credential cannot be decrypted" in logs
            assert key.read_bytes()==wrong_key
            run("docker","stop",failed)
            key.write_bytes(keys["encryptionkey"])
            deploy(name,state,network)
            check(name,state,network,retained=True)
            print("PASS missing retained credentials/database and mismatched valid key rejected; corrected retry",flush=True)

            # Existing Fernet format, with no bot, to verify open gate survives
            # redeploy safely and standalone uses independent state.
            deploy(local,standalone,local_network,standalone=True)
            check(local,standalone,local_network,standalone=True)
            run("docker","stop",*containers(local,standalone))
            key = standalone / "secrets/encryptionkey"
            legacy = base64.urlsafe_b64encode(os.urandom(32)) + b"\n"
            key.write_bytes(legacy)
            gate = standalone / "database/receiver.enabled"
            gate.touch(mode=0o600)
            deploy(local,standalone,local_network,standalone=True)
            check(local,standalone,local_network,standalone=True)
            assert gate.is_file() and key.read_bytes()==legacy
            assert (standalone / "secrets/admintoken").read_bytes()!=keys["admintoken"]
            assert not (state / "database/receiver.enabled").exists()
            print("PASS standalone isolation, legacy Fernet key and retained open gate with no bots",flush=True)
            # Seed a real encrypted token using the legacy format; keep the
            # receiver closed throughout the synthetic bot's lifetime.
            gate.unlink()
            check(local,standalone,local_network,standalone=True,retained=True,seed=True)
            run("docker","stop",*containers(local,standalone))
            deploy(local,standalone,local_network,standalone=True)
            check(local,standalone,local_network,standalone=True,retained=True)
            assert key.read_bytes()==legacy and not gate.exists()
            print("PASS legacy Fernet key decrypts retained bot and inbox after redeploy",flush=True)
        finally:
            for n,s in ((name,state),(local,standalone)):
                ids=containers(n,s)
                if ids:
                    run("docker","rm","-f","-v",*ids)
            networks=run("docker","network","ls","--format","{{.Name}}").splitlines()
            for n in (network,local_network):
                if n in networks:
                    run("docker","network","rm",n)
            assert not run("docker","ps","-aq") and not run("docker","volume","ls","-q")


if __name__=="__main__":
    main()
