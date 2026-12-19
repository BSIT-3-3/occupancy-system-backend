import os

from flasgger import Swagger

from api import register_blueprints
from cli import register_cli_commands
from database import create_app
from database.extensions import socketio
from services.deployment_mode import launcher_config
from services.device.reconciliation_worker import (
    start_reconciliation_worker,
    stop_reconciliation_worker,
)
from simulation.development import configure_app

# Read this before create_app reloads .env with override=True.
app = create_app(launcher_config(os.environ.get("ROOM_OCCUPANCY_LAUNCH_MODE")))

register_blueprints(app)
development_simulation = configure_app(app)
register_cli_commands(app)

# Initialize Swagger
swagger_template = {
    "securityDefinitions": {
        "Bearer": {
            "type": "apiKey",
            "name": "Authorization",
            "in": "header",
            "description": "Enter: Bearer <access_token>"
        }
    },
    "security": [
        {"Bearer": []}
    ]
}


swagger = Swagger(app, template=swagger_template)

if __name__ == "__main__":
    # The factory remains side-effect free for CLI, migrations, and tests.
    # If debug reload is enabled later, start only in Werkzeug's serving child.
    is_reloader_child = os.environ.get("WERKZEUG_RUN_MAIN", "true").lower() == "true"
    worker_started = False
    try:
        if is_reloader_child:
            start_reconciliation_worker(app)
            worker_started = True
        if development_simulation:
            socketio.run(app, host="127.0.0.1", port=5000, debug=False)
        else:
            socketio.run(app, debug=False)
    finally:
        if worker_started:
            stop_reconciliation_worker(app)
