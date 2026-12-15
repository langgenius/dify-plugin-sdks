from collections.abc import Mapping

from werkzeug import Request

from dify_plugin_sdk import Variables
from dify_plugin_sdk.sync import Event


class ContractEvent(Event):
    def _on_event(
        self, request: Request, parameters: Mapping, payload: Mapping
    ) -> Variables:
        return Variables(
            variables={
                "payload": payload,
                "parameters": parameters,
                "body": request.get_data(as_text=True),
            }
        )
