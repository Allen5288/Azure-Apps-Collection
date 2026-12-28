"""Test setup: put the case root on sys.path and shim azure.functions.

The shim lets the function wrappers be tested without installing the
runtime package or running a function host. It only stands in for the
request/response shapes the wrappers touch; the business rules live
in shared/ and need no shim at all.
"""

import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if "azure.functions" not in sys.modules:
    try:
        import azure.functions  # noqa: F401
    except ImportError:
        azure = types.ModuleType("azure")
        functions = types.ModuleType("azure.functions")

        class HttpResponse:
            def __init__(self, body=None, status_code=200, mimetype=None):
                self._body = body
                self.status_code = status_code
                self.mimetype = mimetype

            def get_body(self):
                return (self._body or "").encode()

        class HttpRequest:
            def __init__(self, body=None, params=None, route_params=None,
                         method="GET"):
                self._body = body
                self.params = params or {}
                self.route_params = route_params or {}
                self.method = method

            def get_json(self):
                return json.loads(self._body)

        functions.HttpResponse = HttpResponse
        functions.HttpRequest = HttpRequest
        azure.functions = functions
        sys.modules["azure"] = azure
        sys.modules["azure.functions"] = functions
