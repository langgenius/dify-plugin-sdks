import base64
from collections.abc import Iterator, Mapping
from contextlib import aclosing

import pytest
from werkzeug import Request

from dify_plugin_sdk import (
    CredentialType,
    DatasourceMessage,
    DatasourceOAuthCredentials,
    DatasourceRuntime,
    EventRuntime,
    I18nObject,
    OAuthCredentials,
    OnlineDriveBrowseFilesRequest,
    OnlineDriveDownloadFileRequest,
    ParameterOption,
    Subscription,
    TriggerOAuthCredentials,
    TriggerSubscriptionConstructorRuntime,
    datasource_actions,
    sync,
)
from dify_plugin_sdk.session import use_session

from .plugin.sync_contract.triggers.dispatch import ContractConstructor
from .plugin.sync_contract.triggers.event import ContractEvent
from .sessions import action_session, daemon

pytestmark = pytest.mark.anyio


async def test_sync_providers_reject_wrapped_async_validators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def reject(credentials: Mapping) -> None:  # ruff: ignore[unused-async]
        if not credentials:
            raise ValueError

    def validate(_provider: object, credentials: Mapping) -> object:
        return reject(credentials)

    monkeypatch.setattr(sync.DatasourceProvider, "_validate_credentials", validate)
    monkeypatch.setattr(ContractConstructor, "_validate_api_key", validate)
    runtime = TriggerSubscriptionConstructorRuntime(
        action_session("validate"), CredentialType.API_KEY
    )
    with pytest.raises(TypeError, match="awaitable"):
        await sync.DatasourceProvider.as_async()().validate_credentials({})
    with pytest.raises(TypeError, match="awaitable"):
        await ContractConstructor.as_async()(runtime).validate_api_key({})


async def test_event_options_can_use_the_current_session_and_subscription() -> None:
    class Options(ContractEvent):
        def _fetch_parameter_options(self, parameter: str) -> list[ParameterOption]:
            assert self.runtime.session is sync.get_current_session()
            value = self.runtime.session.storage.get(parameter)
            return [
                ParameterOption(
                    value=value.decode(),
                    label=I18nObject(en_US=self.runtime.subscription.endpoint),
                )
            ]

    with daemon({"data": b"project".hex()}) as (session, calls), use_session(session):
        runtime = EventRuntime(
            session, CredentialType.API_KEY, Subscription(endpoint="https://callback")
        )
        options = await Options.as_async()(runtime).fetch_parameter_options("catalog")
        assert calls == [("storage", {"opt": "get", "key": "catalog"})]
        assert [(item.value, item.label.en_us) for item in options] == [
            ("project", "https://callback")
        ]
        with pytest.raises(NotImplementedError, match="_fetch_parameter_options"):
            await ContractEvent.as_async()(runtime).fetch_parameter_options("catalog")


async def test_trigger_callback_and_refresh_handle_zero_expiry_differently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def issue(
        owner: ContractConstructor,
        *,
        redirect_uri: str,
        system_credentials: Mapping,
        request: Request,
    ) -> OAuthCredentials:
        assert owner.runtime.session is sync.get_current_session()
        return OAuthCredentials(
            credentials={"token": request.args["code"]},
            metadata={"client": system_credentials["client_id"], "url": redirect_uri},
            expires_at=0,
        )

    def refresh(
        owner: ContractConstructor,
        *,
        redirect_uri: str,
        system_credentials: Mapping,
        credentials: Mapping,
    ) -> TriggerOAuthCredentials:
        del owner, redirect_uri, system_credentials
        return TriggerOAuthCredentials(credentials=dict(credentials), expires_at=0)

    monkeypatch.setattr(ContractConstructor, "_oauth_get_credentials", issue)
    monkeypatch.setattr(ContractConstructor, "_oauth_refresh_credentials", refresh)
    session = action_session("callback")
    provider = ContractConstructor.as_async()(
        TriggerSubscriptionConstructorRuntime(session, CredentialType.UNAUTHORIZED)
    )
    with use_session(session), Request.from_values("/?code=abc") as request:
        issued = await provider.oauth_get_credentials(
            "url", {"client_id": "app"}, request
        )
        assert issued == OAuthCredentials(
            credentials={"token": "abc"},
            metadata={"client": "app", "url": "url"},
            expires_at=-1,
        )
        refreshed = await provider.oauth_refresh_credentials(
            "url", {}, issued.credentials
        )
        assert refreshed.credentials == issued.credentials
        assert refreshed.expires_at == 0


async def test_datasource_callback_and_refresh_keep_account_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def issue(
        owner: sync.DatasourceProvider, uri: str, system: Mapping, callback: Request, /
    ) -> DatasourceOAuthCredentials:
        del owner, uri
        return DatasourceOAuthCredentials(
            credentials={"token": callback.args["code"]},
            name=system["name"],
            expires_at=None,
        )

    def refresh(
        owner: sync.DatasourceProvider, uri: str, system: Mapping, previous: Mapping, /
    ) -> DatasourceOAuthCredentials:
        del owner, uri
        return DatasourceOAuthCredentials(
            credentials=dict(previous), name=system["name"], expires_at=None
        )

    monkeypatch.setattr(sync.DatasourceProvider, "_oauth_get_credentials", issue)
    monkeypatch.setattr(sync.DatasourceProvider, "_oauth_refresh_credentials", refresh)
    provider = sync.DatasourceProvider.as_async()()
    system = {"name": "Ada"}
    with Request.from_values("/?code=abc") as request:
        issued = await provider.oauth_get_credentials("url", system, request)
    assert issued == OAuthCredentials(
        credentials={"token": "abc"},
        metadata={"name": "Ada", "avatar_url": None},
        expires_at=-1,
    )
    assert (
        await provider.oauth_refresh_credentials("url", system, issued.credentials)
        == issued
    )


async def test_drive_download_chunks_and_closes_without_reading_ahead() -> None:
    closed: list[str] = []
    content = bytes(range(256)) * 32

    class Drive(sync.OnlineDriveDatasource):
        chunked = False

        @property
        def accepts_download_chunks(self) -> bool:
            return self.chunked and self.session.storage.exist("chunks")

        def _download_file(
            self, request: OnlineDriveDownloadFileRequest
        ) -> Iterator[DatasourceMessage]:
            # Keep the iterator alive so garbage collection cannot mask a missing close.
            self.files = self._files(request)
            return self.files

        def _files(
            self, request: OnlineDriveDownloadFileRequest
        ) -> Iterator[DatasourceMessage]:
            assert self.session is sync.get_current_session()
            try:
                yield self.create_blob_message(b"first")
                self.chunked = True
                yield self.create_blob_message(content)
                pytest.fail("unexpected read ahead")
            finally:
                closed.append(request.id)

    with daemon({"data": True}) as (session, calls), use_session(session):
        runtime = DatasourceRuntime({}, "user", session.session_id)
        drive = Drive.as_async()(runtime, session)
        request = OnlineDriveDownloadFileRequest(id="binary")
        async with aclosing(drive.download_file(request)) as files:
            (first,) = datasource_actions._download(drive, await anext(files))
            assert first["type"] == "blob"
            parts = list(datasource_actions._download(drive, await anext(files)))
            assert len(parts) > 1
            assert all(part["type"] == "blob_chunk" for part in parts)
            assert (
                b"".join(base64.b64decode(part["message"]["blob"]) for part in parts)
                == content
            )
    assert calls == [("storage", {"opt": "exist", "key": "chunks"})]
    assert closed == ["binary"]


def test_unsupported_provider_operations_identify_missing_hooks() -> None:
    provider = sync.DatasourceProvider()
    with pytest.raises(NotImplementedError, match="implemented by a subclass"):
        provider.validate_credentials({})
    with pytest.raises(NotImplementedError, match="implemented by a subclass"):
        provider.oauth_get_authorization_url("url", {})
    with (
        Request.from_values("/") as request,
        pytest.raises(NotImplementedError, match="implemented by a subclass"),
    ):
        provider.oauth_get_credentials("url", {}, request)
    with pytest.raises(NotImplementedError, match="_oauth_refresh_credentials"):
        provider.oauth_refresh_credentials("url", {}, {})
    with pytest.raises(NotImplementedError, match="_oauth_revoke_credentials"):
        provider.oauth_revoke_credentials({}, {})
    drive = sync.OnlineDriveDatasource(
        DatasourceRuntime({}, None, None), sync.Session(action_session("drive"))
    )
    assert not drive.accepts_download_chunks
    with pytest.raises(NotImplementedError, match="implemented by a subclass"):
        drive.browse_files(OnlineDriveBrowseFilesRequest(prefix=None))
    with pytest.raises(NotImplementedError, match="implemented by a subclass"):
        drive.download_file(OnlineDriveDownloadFileRequest(id="file"))
