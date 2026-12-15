#!/usr/bin/python3

"""wlanpi_webui.oauth: OAuth login and consent UI blueprint."""

from flask import Blueprint

bp = Blueprint("oauth", __name__)

from wlanpi_webui.oauth import oauth
