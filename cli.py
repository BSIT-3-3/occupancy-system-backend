import click
from flask import current_app
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.security import generate_password_hash

from database.extensions import db
from database.models.role import Role
from database.models.user import User
from services.activity_log.logs import add_log
from services.device.monitoring import reconcile_offline_devices


def register_cli_commands(app):
    @app.cli.command("create-admin")
    @click.option("--username", prompt=True)
    @click.password_option(prompt=True, confirmation_prompt=True)
    def create_admin(username, password):
        """Create an admin account from an operator-controlled shell."""
        username = username.strip()
        if not username:
            raise click.ClickException("Username is required.")
        if len(password) < 8:
            raise click.ClickException("Admin passwords must be at least 8 characters.")

        try:
            if User.query.filter_by(username=username).first() is not None:
                raise click.ClickException(
                    "An account with that username already exists."
                )

            role = Role.query.filter_by(role_name="ADMIN").first()
            if role is None:
                role = Role(role_name="ADMIN", description="System administrator")
                db.session.add(role)
                db.session.flush()

            user = User(
                username=username,
                password=generate_password_hash(password),
                full_name=username,
                role_id=role.role_id,
                status="ACTIVE",
            )
            db.session.add(user)
            db.session.flush()
            add_log(
                category="AUDIT",
                event_type="ADMIN_BOOTSTRAPPED",
                resource_type="user",
                resource_id=str(user.user_id),
                details={"source": "cli"},
            )
            db.session.commit()
        except click.ClickException:
            db.session.rollback()
            raise
        except IntegrityError:
            db.session.rollback()
            raise click.ClickException("An account with that username already exists.")
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception("Admin bootstrap failed")
            raise click.ClickException(
                "Admin account creation failed. Check application logs."
            ) from None
        click.echo("Admin account created.")

    @app.cli.command("reconcile-device-status")
    def reconcile_device_status():
        """Mark registered devices offline after their heartbeat timeout.

        This standalone CLI process has no connected Socket.IO administrator
        clients, so status events are not delivered to a running server's clients.
        The committed database transitions and their history remain authoritative.
        """
        try:
            changed = reconcile_offline_devices(
                current_app.config["DEVICE_HEARTBEAT_TIMEOUT_SECONDS"]
            )
        except SQLAlchemyError as error:
            db.session.rollback()
            current_app.logger.error(
                "Device status reconciliation failed (%s)", type(error).__name__
            )
            raise click.ClickException(
                "Device status reconciliation failed. Check application logs."
            ) from None

        click.echo(f"Marked {changed} device(s) offline.")
