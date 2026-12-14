import os
import re

from odoo import fields, models
from odoo.addons.runbot.common import make_github_session, rfind
from odoo.addons.runbot.container import Command

API_TIMEOUT = 30
UPLOAD_TIMEOUT = 600

ODOO_TURN_STEP = "wait-odoo-turno"
# A build in these steps holds the turn: its database is at upgrade.odoo.com or on its way back.
ODOO_HOLD_STEPS = ("send-db-to-upgrade", "get-db-from-odoo")
ODOO_WAIT_LIMIT = 60 * 60
# Estimated length of one pass through upgrade.odoo.com, to cut on arrival when the queue is too long.
ODOO_PASS_TIME = 20 * 60
ODOO_POLL_INTERVAL = 2 * 60
ODOO_CUT_MARK = "odoo-turn: CUT"
# Asks the turn route until it is the build's turn. The exit code does not change the result of a python
# step: a cut goes to the log, and _odoo_turn_results makes the build ko.
ODOO_TURN_SCRIPT = """
URL="%(url)s"
QUERY="?arrival=1"
WAITED=0
while :; do
  RESP=$(curl -sf --max-time 20 "$URL$QUERY" || true)
  QUERY=""
  LINE=$(echo "$RESP" | python3 -c 'import json, sys; r = json.load(sys.stdin); print(r["state"], r["message"])' 2>/dev/null || true)
  read -r STATE MESSAGE <<< "$LINE"
  case "$STATE" in
    go) echo "odoo-turn: $MESSAGE"; exit 0 ;;
    cut) echo "%(cut)s $MESSAGE"; exit 0 ;;
    wait) echo "odoo-turn: $MESSAGE" ;;
    *) echo "odoo-turn: no answer from $URL" ;;
  esac
  if [ "$WAITED" -ge %(limit)d ]; then
    echo "%(cut)s no turn after $WAITED s, last answer: ${LINE:-none}. Rebuild it later."
    exit 0
  fi
  sleep %(poll)d
  WAITED=$((WAITED + %(poll)d))
done
"""


class RunbotBuild(models.Model):
    _inherit = "runbot.build"

    def _upload_dump_to_release(self, repo, tag):
        """Upload logs/<dest>-upgraded.zip to the GitHub release ``tag`` of ``repo``
        ("owner/name"), creating the release if needed, and delete the assets of earlier builds.

        Meant for the python code of a config step. It never raises and logs at INFO level:
        a WARNING would turn the build to warn, and Fase B only takes green builds.
        """
        self.ensure_one()
        func = "upload_dump_to_release"
        zip_path = self._path("logs", f"{self.dest}-upgraded.zip")
        owner, _sep, repo_name = repo.partition("/")
        remote = (
            self.env["runbot.remote"]
            .sudo()
            .search([("owner", "=", owner), ("repo_name", "=", repo_name), ("token", "!=", False)], limit=1)
        )
        if not os.path.isfile(zip_path):
            self._log(func, f"Nothing uploaded: {os.path.basename(zip_path)} does not exist")
            return False
        if not remote:
            self._log(func, f"Nothing uploaded: no remote of {repo} has a token")
            return False

        session = make_github_session(remote.token)
        api_url = f"https://api.{remote.repo_domain}/repos/{repo}"
        asset_name = f"{tag}-{self.id}.zip"
        try:
            response = session.get(f"{api_url}/releases/tags/{tag}", timeout=API_TIMEOUT)
            if response.status_code == 404:
                response = session.post(
                    f"{api_url}/releases",
                    json={"tag_name": tag, "name": tag, "prerelease": True},
                    timeout=API_TIMEOUT,
                )
            response.raise_for_status()
            release = response.json()
            with open(zip_path, "rb") as dump:
                response = session.post(
                    release["upload_url"].split("{")[0],
                    params={"name": asset_name},
                    data=dump,
                    headers={"Content-Type": "application/zip"},
                    timeout=UPLOAD_TIMEOUT,
                )
            response.raise_for_status()
        except Exception as e:
            message = f"Could not upload the dump to the release {tag} of {repo}: {e}"
            response = getattr(e, "response", None)
            if response is not None:
                message += f"\n{response.text[:300]}"
                if response.status_code in (401, 403, 404):
                    message += (
                        f"\nThe token of the {repo} remote must be able to write in the repo: classic with"
                        " the `repo` scope or fine-grained with `Contents: write`."
                    )
            self._log(func, message.replace(remote.token, "***"))
            return False
        message = f"Dump uploaded to the release {tag} of {repo} as {asset_name}"
        try:
            # Earlier builds' assets, and the empty one a failed upload can leave (GitHub 502).
            for asset in release["assets"]:
                session.delete(f"{api_url}/releases/assets/{asset['id']}", timeout=API_TIMEOUT).raise_for_status()
        except Exception as e:
            message += f", but the assets of earlier builds were not all deleted: {e}"
        self._log(func, message.replace(remote.token, "***"))
        return True

    def _get_odoo_queue(self):
        """Builds in the queue to upgrade.odoo.com, in the order they take the turn: first the ones that hold it,
        then the ones waiting, by order of arrival at the wait step. Steps are looked up by name: their ids change
        from one runbot database to another."""
        steps = self.env["runbot.build.config.step"].sudo().search([("name", "in", [ODOO_TURN_STEP, *ODOO_HOLD_STEPS])])
        builds = self.sudo().search(
            [("local_state", "=", "testing"), ("active_step", "in", steps.ids)], order="job_start, id"
        )
        holding = builds.filtered(lambda build: build.active_step.name in ODOO_HOLD_STEPS)
        return holding + (builds - holding)

    def _odoo_turn(self, arrival=False):
        """Tell this build, waiting in the wait-odoo-turno step, whether it can send its database to upgrade.odoo.com.

        upgrade.odoo.com runs one request at a time: a new one archives the one in progress. The build cuts when it
        has waited ODOO_WAIT_LIMIT or, on ``arrival``, when the builds ahead would not finish in that time.
        Returns a dict with ``state`` (go, wait or cut), ``message``, ``position``, ``ahead`` and ``waited``.
        """
        self.ensure_one()
        queue = self._get_odoo_queue()
        if self not in queue:
            return {
                "build": self.id,
                "state": "go",
                "message": f"build {self.id} is not in the {ODOO_TURN_STEP} step, so it has no turn to wait for",
            }
        position = queue.ids.index(self.id)
        ahead = queue[:position]
        waited = int((fields.Datetime.now() - self.job_start).total_seconds()) if self.job_start else 0
        names = ", ".join(f"{build.id} ({build.active_step.name})" for build in ahead)
        limit = ODOO_WAIT_LIMIT // 60
        if not ahead:
            state, message = "go", f"turn of build {self.id} after {waited // 60} min in the queue"
        elif waited >= ODOO_WAIT_LIMIT:
            state = "cut"
            message = f"{limit} min in the queue and still {len(ahead)} ahead: {names}. Rebuild it later."
        elif arrival and len(ahead) * ODOO_PASS_TIME > ODOO_WAIT_LIMIT:
            state = "cut"
            message = f"{len(ahead)} ahead, they would not finish in {limit} min: {names}. Rebuild it later."
        else:
            state, message = "wait", f"place {position + 1}, after {waited // 60} min in the queue. Ahead: {names}"
        return {
            "build": self.id,
            "state": state,
            "message": message,
            "position": position + 1,
            "ahead": ahead.ids,
            "waited": waited,
        }

    def _odoo_turn_docker_params(self, log_path):
        """docker_params for the python code of the wait-odoo-turno step::

            docker_params = build._odoo_turn_docker_params(log_path)

        The container waits for the turn without holding a runbot worker: it asks the turn route every
        ODOO_POLL_INTERVAL seconds until it is its turn or it must cut.
        """
        self.ensure_one()
        base_url = self.env["ir.config_parameter"].sudo().get_param("web.base.url", "").rstrip("/")
        script = ODOO_TURN_SCRIPT % {
            "url": f"{base_url}/runbot/upgrade/odoo_turn/{self.id}",
            "cut": ODOO_CUT_MARK,
            # The route cuts at ODOO_WAIT_LIMIT; the container only cuts alone when the route does not answer.
            "limit": ODOO_WAIT_LIMIT + ODOO_POLL_INTERVAL,
            "poll": ODOO_POLL_INTERVAL,
        }
        return {
            # Command keeps an element with double quotes as it is, so the script runs as written.
            "cmd": Command([], [script.strip()], []),
            "log_path": log_path,
            "build_dir": self._path(),
            "container_name": self._get_docker_name(),
            "network_enabled": True,
        }

    def _odoo_turn_results(self, log_path):
        """return_value for the python result code of the wait-odoo-turno step::

            return_value = build._odoo_turn_results(log_path)

        A cut makes the build ko; the step needs "Break after this step if build is ko" so that nothing is sent.
        """
        self.ensure_one()
        cuts = rfind(log_path, f"{re.escape(ODOO_CUT_MARK)} (.*)")
        if not cuts:
            return {}
        self._log("odoo_turn", f"Cut while waiting for upgrade.odoo.com: {cuts[-1]}", level="ERROR")
        return {"local_result": "ko"}
