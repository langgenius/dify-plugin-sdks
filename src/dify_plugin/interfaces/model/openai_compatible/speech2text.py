import pathlib
from http import HTTPStatus
from typing import IO

import requests

from dify_plugin.errors.model import (
    CredentialsValidateFailedError,
    InvokeBadRequestError,
)
from dify_plugin.interfaces.model.openai_compatible.common import (
    _CommonOaiApiCompat,
    credentials_validation_error_message,
    describe_upstream_http_error,
)
from dify_plugin.interfaces.model.speech2text_model import Speech2TextModel


class OAICompatSpeech2TextModel(_CommonOaiApiCompat, Speech2TextModel):
    """Model class for OpenAI Compatible Speech to text model."""

    def _invoke(
        self,
        model: str,
        credentials: dict,
        file: IO[bytes],
        user: str | None = None,
    ) -> str:
        """Invoke speech2text model

        :param model: model name
        :param credentials: model credentials
        :param file: audio file
        :param user: unique user id
        :return: text for given audio file

        Returns:
            The return value.

        Raises:
            InvokeBadRequestError: If model invocation fails.
        """
        del user
        headers = {}

        api_key = credentials.get("api_key")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        endpoint_url = self._join_endpoint_url(
            credentials.get("endpoint_url", "https://api.openai.com/v1/"),
            "audio/transcriptions",
        )

        payload = {"model": credentials.get("endpoint_model_name", model)}
        files = [("file", file)]
        response = requests.post(
            endpoint_url,
            headers=headers,
            data=payload,
            files=files,
            timeout=(10, 300),
        )

        if response.status_code != HTTPStatus.OK:
            raise InvokeBadRequestError(describe_upstream_http_error(response))
        response_data = response.json()
        return response_data["text"]

    def validate_credentials(self, model: str, credentials: dict) -> None:
        """Validate model credentials

        :param model: model name
        :param credentials: model credentials
        :return:

        Raises:
            CredentialsValidateFailedError: If credentials validation fails.
        """
        try:
            audio_file_path = self._get_demo_file_path()

            with pathlib.Path(audio_file_path).open("rb") as audio_file:
                self._invoke(model, credentials, audio_file)
        except Exception as ex:
            raise CredentialsValidateFailedError(
                credentials_validation_error_message(ex)
            ) from ex
