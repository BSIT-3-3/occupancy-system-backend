from flasgger import Swagger

from api import register_blueprints
from cli import register_cli_commands
from database import create_app
from database.extensions import socketio

app = create_app()

register_blueprints(app)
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
    socketio.run(app, debug=False)
