from odoo import http
from odoo.http import request


class RunbotUpgrade(http.Controller):
    @http.route(["/runbot/upgrade/odoo_turn/<int:build_id>"], type="http", auth="public", methods=["GET"])
    def odoo_turn(self, build_id, arrival=None, **kwargs):
        """Turn of a build in the queue to upgrade.odoo.com, for the container of the wait-odoo-turno step."""
        build = request.env["runbot.build"].sudo().browse(build_id).exists()
        if not build:
            raise request.not_found()
        return request.make_json_response(build._odoo_turn(arrival=bool(arrival)))
