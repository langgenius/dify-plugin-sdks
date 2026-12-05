from collections.abc import Mapping
from typing import Any

from werkzeug import Request

from dify_plugin_async.i18n import I18nObject
from dify_plugin_async.tool_schema import ParameterOption
from dify_plugin_async.trigger import Event, EventIgnoreError, Variables


class ContractEvent(Event):
    async def _on_event(
        self,
        request: Request,
        parameters: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Variables:
        if parameters.get("ignore"):
            msg = "event filtered"
            raise EventIgnoreError(msg)
        return Variables(
            variables={
                "payload": payload,
                "parameters": parameters,
                "body": request.get_data(as_text=True),
            }
        )

    async def _fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
        return [ParameterOption(value="echo", label=I18nObject(en_US=parameter))]
