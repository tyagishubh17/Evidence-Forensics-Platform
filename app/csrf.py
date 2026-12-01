"""
Cross-site request forgery (CSRF) protection for the app's HTML forms.

Every state-changing request (POST, PUT, PATCH, DELETE) must carry a
`csrf_token` form field that matches the random token stored in the user's
signed session. A page on another site cannot read that token, so it cannot
make the investigator's browser submit a form here (for example, to purge
evidence) without the investigator knowing.

Templates add the token to a form with:
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">

Set CSRF_ENABLED = False in the config to switch the check off (tests do this
for requests that are not about CSRF).
"""
import secrets

from flask import current_app, flash, redirect, request, session, url_for

SESSION_KEY = "_csrf_token"
FORM_FIELD = "csrf_token"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def get_csrf_token():
    """Return this session's CSRF token, creating it on first use."""
    token = session.get(SESSION_KEY)
    if token is None:
        token = secrets.token_urlsafe(32)
        session[SESSION_KEY] = token
    return token


def init_csrf(app):
    """Expose csrf_token() to templates and check the token on unsafe requests."""
    app.jinja_env.globals["csrf_token"] = get_csrf_token

    @app.before_request
    def check_csrf_token():
        if request.method not in UNSAFE_METHODS:
            return None
        if not current_app.config.get("CSRF_ENABLED", True):
            return None

        expected = session.get(SESSION_KEY)
        sent = request.form.get(FORM_FIELD, "")
        if expected and sent and secrets.compare_digest(expected.encode(), sent.encode("utf-8")):
            return None

        current_app.logger.warning("Rejected %s %s: missing or invalid CSRF token",
                                   request.method, request.path)
        flash("This form has expired or did not come from this site, so it was not "
              "processed. Please try again.", "error")
        return redirect(url_for("main.index"))
