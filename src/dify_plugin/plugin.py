import base64
import logging
import uuid
from collections.abc import Generator
from contextlib import closing
from typing import Any

from pydantic import RootModel
from yarl import URL

from dify_plugin.config.config import DifyPluginEnv, InstallMethod
from dify_plugin.config.logger_format import plugin_logger_handler
from dify_plugin.core.entities.message import InitializeMessage
from dify_plugin.core.entities.plugin.request import (
    AgentActions,
    DatasourceActions,
    DynamicParameterActions,
    EndpointActions,
    ModelActions,
    OAuthActions,
    PluginInvokeType,
    ToolActions,
    TriggerActions,
)
from dify_plugin.core.plugin_executor import PluginExecutor
from dify_plugin.core.plugin_registration import PluginRegistration
from dify_plugin.core.runtime import Session
from dify_plugin.core.server.__base.request_reader import RequestReader
from dify_plugin.core.server.__base.response_writer import ResponseWriter
from dify_plugin.core.server.io_server import IOServer
from dify_plugin.core.server.router import Router
from dify_plugin.core.server.serverless.request_reader import ServerlessRequestReader
from dify_plugin.core.server.stdio.request_reader import StdioRequestReader
from dify_plugin.core.server.stdio.response_writer import StdioResponseWriter
from dify_plugin.core.server.tcp.request_reader import TCPReaderWriter
from dify_plugin.entities.datasource import DatasourceMessage
from dify_plugin.entities.tool import ToolInvokeMessage

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
logger.addHandler(plugin_logger_handler)

# Preserve inline downloads for older consumers and leave room for Base64 and
# message metadata under the daemon's default 5 MiB line limit.
ONLINE_DRIVE_INLINE_BLOB_LIMIT = 3 * 1024 * 1024


class Plugin(IOServer, Router):
    def __init__(self, config: DifyPluginEnv) -> None:
        """Initialize plugin"""
        # load plugin configuration
        self.registration = PluginRegistration(config)

        if InstallMethod.Local == config.INSTALL_METHOD:
            request_reader, response_writer = self._launch_local_stream(config)
        elif InstallMethod.Remote == config.INSTALL_METHOD:
            request_reader, response_writer = self._launch_remote_stream(config)
        elif InstallMethod.Serverless == config.INSTALL_METHOD:
            request_reader, response_writer = self._launch_serverless_stream(config)
        else:
            msg = "Invalid install method"
            raise ValueError(msg)

        # set default response writer
        self.default_response_writer = response_writer

        # initialize plugin executor
        self.plugin_executer = PluginExecutor(config, self.registration)

        IOServer.__init__(self, config, request_reader, response_writer)
        Router.__init__(self, request_reader, response_writer)

        # register io routes
        self._register_request_routes()

    def _launch_local_stream(
        self,
        config: DifyPluginEnv,
    ) -> tuple[RequestReader, ResponseWriter | None]:
        """Launch local stream"""
        del config
        reader = StdioRequestReader()
        writer = StdioResponseWriter()
        writer.write(self.registration.configuration.model_dump_json() + "\n\n")

        self._log_configuration()
        return reader, writer

    def _launch_remote_stream(
        self,
        config: DifyPluginEnv,
    ) -> tuple[RequestReader, ResponseWriter | None]:
        """Launch remote stream"""
        if not config.REMOTE_INSTALL_KEY:
            msg = "Missing remote install key"
            raise ValueError(msg)

        install_host, install_port = self._get_remote_install_host_and_port(config)
        logger.debug("Remote installing to %s:%s", install_host, install_port)

        tcp_stream = TCPReaderWriter(
            install_host,
            install_port,
            config.REMOTE_INSTALL_KEY,
            on_connected=lambda: self._initialize_tcp_stream(tcp_stream),
        )

        tcp_stream.launch()

        return tcp_stream, tcp_stream

    def _initialize_tcp_stream(
        self,
        tcp_stream: TCPReaderWriter,
    ) -> None:
        class List(RootModel):
            root: list[Any]

        tcp_stream.write(
            InitializeMessage(
                type=InitializeMessage.Type.MANIFEST_DECLARATION,
                data=self.registration.configuration.model_dump(),
            ).model_dump_json()
            + "\n\n",
        )

        if self.registration.tools_configuration:
            tcp_stream.write(
                InitializeMessage(
                    type=InitializeMessage.Type.TOOL_DECLARATION,
                    data=List(root=self.registration.tools_configuration).model_dump(),
                ).model_dump_json()
                + "\n\n",
            )

        if self.registration.models_configuration:
            tcp_stream.write(
                InitializeMessage(
                    type=InitializeMessage.Type.MODEL_DECLARATION,
                    data=List(root=self.registration.models_configuration).model_dump(),
                ).model_dump_json()
                + "\n\n",
            )

        if self.registration.endpoints_configuration:
            tcp_stream.write(
                InitializeMessage(
                    type=InitializeMessage.Type.ENDPOINT_DECLARATION,
                    data=List(
                        root=self.registration.endpoints_configuration,
                    ).model_dump(),
                ).model_dump_json()
                + "\n\n",
            )

        if self.registration.agent_strategies_configuration:
            tcp_stream.write(
                InitializeMessage(
                    type=InitializeMessage.Type.AGENT_STRATEGY_DECLARATION,
                    data=List(
                        root=self.registration.agent_strategies_configuration,
                    ).model_dump(),
                ).model_dump_json()
                + "\n\n",
            )

        if self.registration.datasource_configuration:
            tcp_stream.write(
                InitializeMessage(
                    type=InitializeMessage.Type.DATASOURCE_DECLARATION,
                    data=List(
                        root=self.registration.datasource_configuration,
                    ).model_dump(),
                ).model_dump_json()
                + "\n\n",
            )

        if self.registration.triggers_configuration:
            tcp_stream.write(
                InitializeMessage(
                    type=InitializeMessage.Type.TRIGGER_DECLARATION,
                    data=List(
                        root=self.registration.triggers_configuration,
                    ).model_dump(),
                ).model_dump_json()
                + "\n\n",
            )

        for file in self.registration.files:
            for offset in range(0, len(file.data), 8192):
                tcp_stream.write(
                    InitializeMessage(
                        type=InitializeMessage.Type.ASSET_CHUNK,
                        data=InitializeMessage.AssetChunk(
                            filename=file.filename,
                            data=base64.b64encode(
                                file.data[offset : offset + 8192]
                            ).decode(),
                            end=offset + 8192 >= len(file.data),
                        ).model_dump(),
                    ).model_dump_json()
                    + "\n\n",
                )

        tcp_stream.write(
            InitializeMessage(
                type=InitializeMessage.Type.END,
                data={},
            ).model_dump_json()
            + "\n\n",
        )

        self._log_configuration()

    def _launch_serverless_stream(
        self,
        config: DifyPluginEnv,
    ) -> tuple[RequestReader, ResponseWriter | None]:
        """Launch Serverless stream"""
        serverless = ServerlessRequestReader(
            host=config.SERVERLESS_HOST,
            port=config.SERVERLESS_PORT,
            worker_class=config.SERVERLESS_WORKER_CLASS,
            workers=config.SERVERLESS_WORKERS,
            worker_connections=config.SERVERLESS_WORKER_CONNECTIONS,
            threads=config.SERVERLESS_THREADS,
            max_single_connection_lifetime=config.MAX_REQUEST_TIMEOUT,
            max_total_connection_lifetime=config.MAX_REQUEST_TOTAL_TIMEOUT,
        )
        serverless.launch()

        return serverless, None

    def _log_configuration(self) -> None:
        """Log plugin configuration"""
        for tool in self.registration.tools_configuration:
            logger.info("Installed tool: %s", tool.identity.name)
        for model in self.registration.models_configuration:
            logger.info("Installed model: %s", model.provider)
        for endpoint in self.registration.endpoints_configuration:
            logger.info(
                "Installed endpoint: %s",
                [e.path for e in endpoint.endpoints],
            )
        for agent in self.registration.agent_strategies_configuration:
            logger.info("Installed agent: %s", agent.identity.name)
        for trigger_provider in self.registration.triggers_configuration:
            logger.info(
                "Installed trigger provider: %s",
                trigger_provider.identity.name,
            )

    def _register_request_routes(self) -> None:
        """Register routes"""
        self.register_route(
            self.plugin_executer.invoke_tool,
            lambda data: (
                data.get("type") == PluginInvokeType.Tool.value
                and data.get("action") == ToolActions.InvokeTool.value
            ),
        )

        self.register_route(
            self.plugin_executer.validate_tool_provider_credentials,
            lambda data: (
                data.get("type") == PluginInvokeType.Tool.value
                and data.get("action") == ToolActions.ValidateCredentials.value
            ),
        )

        self.register_route(
            self.plugin_executer.get_tool_runtime_parameters,
            lambda data: (
                data.get("type") == PluginInvokeType.Tool.value
                and data.get("action") == ToolActions.GetToolRuntimeParameters.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_agent_strategy,
            lambda data: (
                data.get("type") == PluginInvokeType.Agent.value
                and data.get("action") == AgentActions.InvokeAgentStrategy.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_llm,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.InvokeLLM.value
            ),
        )

        self.register_route(
            self.plugin_executer.start_llm_polling,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.StartPolling.value
            ),
        )

        self.register_route(
            self.plugin_executer.check_llm_polling,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.CheckPolling.value
            ),
        )

        self.register_route(
            self.plugin_executer.get_llm_num_tokens,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.GetLLMNumTokens.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_text_embedding,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.InvokeTextEmbedding.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_multimodal_embedding,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.InvokeMultimodalEmbedding.value
            ),
        )

        self.register_route(
            self.plugin_executer.get_text_embedding_num_tokens,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.GetTextEmbeddingNumTokens.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_rerank,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.InvokeRerank.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_multimodal_rerank,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.InvokeMultimodalRerank.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_tts,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.InvokeTTS.value
            ),
        )

        self.register_route(
            self.plugin_executer.get_tts_model_voices,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.GetTTSVoices.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_speech_to_text,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.InvokeSpeech2Text.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_moderation,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.InvokeModeration.value
            ),
        )

        self.register_route(
            self.plugin_executer.validate_model_provider_credentials,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.ValidateProviderCredentials.value
            ),
        )

        self.register_route(
            self.plugin_executer.validate_model_credentials,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.ValidateModelCredentials.value
            ),
        )

        self.register_route(
            self.plugin_executer.invoke_endpoint,
            lambda data: (
                data.get("type") == PluginInvokeType.Endpoint.value
                and data.get("action") == EndpointActions.InvokeEndpoint.value
            ),
        )

        self.register_route(
            self.plugin_executer.get_ai_model_schemas,
            lambda data: (
                data.get("type") == PluginInvokeType.Model.value
                and data.get("action") == ModelActions.GetAIModelSchemas.value
            ),
        )

        self.register_route(
            self.plugin_executer.validate_datasource_credentials,
            lambda data: (
                data.get("type") == PluginInvokeType.Datasource.value
                and data.get("action") == DatasourceActions.ValidateCredentials.value
            ),
        )

        self.register_route(
            self.plugin_executer.datasource_crawl_website,
            lambda data: (
                data.get("type") == PluginInvokeType.Datasource.value
                and data.get("action")
                == DatasourceActions.InvokeWebsiteDatasourceGetCrawl.value
            ),
        )

        self.register_route(
            self.plugin_executer.datasource_get_page_content,
            lambda data: (
                data.get("type") == PluginInvokeType.Datasource.value
                and data.get("action")
                == DatasourceActions.InvokeOnlineDocumentDatasourceGetPageContent.value
            ),
        )

        self.register_route(
            self.plugin_executer.datasource_get_pages,
            lambda data: (
                data.get("type") == PluginInvokeType.Datasource.value
                and data.get("action")
                == DatasourceActions.InvokeOnlineDocumentDatasourceGetPages.value
            ),
        )

        self.register_route(
            self.plugin_executer.get_oauth_authorization_url,
            lambda data: (
                data.get("type") == PluginInvokeType.OAuth.value
                and data.get("action") == OAuthActions.GetAuthorizationUrl.value
            ),
        )

        self.register_route(
            self.plugin_executer.get_oauth_credentials,
            lambda data: (
                data.get("type") == PluginInvokeType.OAuth.value
                and data.get("action") == OAuthActions.GetCredentials.value
            ),
        )

        self.register_route(
            self.plugin_executer.refresh_oauth_credentials,
            lambda data: (
                data.get("type") == PluginInvokeType.OAuth.value
                and data.get("action") == OAuthActions.RefreshCredentials.value
            ),
        )

        self.register_route(
            self.plugin_executer.revoke_oauth_credentials,
            lambda data: (
                data.get("type") == PluginInvokeType.OAuth.value
                and data.get("action") == OAuthActions.RevokeCredentials.value
            ),
        )

        self.register_route(
            self.plugin_executer.datasource_online_drive_browse_files,
            lambda data: (
                data.get("type") == PluginInvokeType.Datasource.value
                and data.get("action")
                == DatasourceActions.InvokeOnlineDriveBrowseFiles.value
            ),
        )

        self.register_route(
            self.plugin_executer.datasource_online_drive_download_file,
            lambda data: (
                data.get("type") == PluginInvokeType.Datasource.value
                and data.get("action")
                == DatasourceActions.InvokeOnlineDriveDownloadFile.value
            ),
        )

        self.register_route(
            self.plugin_executer.fetch_parameter_options,
            lambda data: (
                data.get("type") == PluginInvokeType.DynamicParameter.value
                and data.get("action")
                == DynamicParameterActions.FetchParameterOptions.value
            ),
        )

        # Trigger routes
        self.register_route(
            self.plugin_executer.invoke_trigger_event,
            lambda data: (
                data.get("type") == PluginInvokeType.Trigger.value
                and data.get("action") == TriggerActions.InvokeTriggerEvent.value
            ),
        )

        self.register_route(
            self.plugin_executer.validate_trigger_provider_credentials,
            lambda data: (
                data.get("type") == PluginInvokeType.Trigger.value
                and data.get("action")
                == TriggerActions.ValidateProviderCredentials.value
            ),
        )

        self.register_route(
            self.plugin_executer.dispatch_trigger_event,
            lambda data: (
                data.get("type") == PluginInvokeType.Trigger.value
                and data.get("action") == TriggerActions.DispatchTriggerEvent.value
            ),
        )
        self.register_route(
            self.plugin_executer.subscribe_trigger,
            lambda data: (
                data.get("type") == PluginInvokeType.Trigger.value
                and data.get("action") == TriggerActions.SubscribeTrigger.value
            ),
        )
        self.register_route(
            self.plugin_executer.unsubscribe_trigger,
            lambda data: (
                data.get("type") == PluginInvokeType.Trigger.value
                and data.get("action") == TriggerActions.UnsubscribeTrigger.value
            ),
        )
        self.register_route(
            self.plugin_executer.refresh_trigger,
            lambda data: (
                data.get("type") == PluginInvokeType.Trigger.value
                and data.get("action") == TriggerActions.RefreshTrigger.value
            ),
        )

    def _execute_request(
        self,
        session_id: str,
        data: dict,
        reader: RequestReader,
        writer: ResponseWriter,
        conversation_id: str | None = None,
        message_id: str | None = None,
        app_id: str | None = None,
        endpoint_id: str | None = None,
        context: dict | None = None,
    ) -> None:
        """Accept requests and execute
        :param session_id: session id, unique for each request
        :param data: request data
        """
        session = Session(
            session_id=session_id,
            executor=self.executer,
            reader=reader,
            writer=writer,
            install_method=self.config.INSTALL_METHOD,
            dify_plugin_daemon_url=self.config.DIFY_PLUGIN_DAEMON_URL,
            conversation_id=conversation_id,
            message_id=message_id,
            app_id=app_id,
            endpoint_id=endpoint_id,
            context=context,
            max_invocation_timeout=self.config.MAX_INVOCATION_TIMEOUT,
        )
        response = self.dispatch(session, data)
        if not response:
            return

        if isinstance(response, Generator):
            with closing(response):
                for message in response:
                    if (
                        isinstance(message, ToolInvokeMessage | DatasourceMessage)
                        and isinstance(message.message, ToolInvokeMessage.BlobMessage)
                        and (
                            isinstance(message, ToolInvokeMessage)
                            or (
                                data.get("action")
                                == DatasourceActions.InvokeOnlineDriveDownloadFile.value
                                and len(message.message.blob)
                                > ONLINE_DRIVE_INLINE_BLOB_LIMIT
                            )
                        )
                    ):
                        id_ = uuid.uuid4().hex
                        blob = message.message.blob
                        if isinstance(message, ToolInvokeMessage):
                            message.message.blob = id_.encode("utf-8")
                            message_type = ToolInvokeMessage
                        else:
                            message_type = DatasourceMessage
                        chunk_offsets = range(0, len(blob), 8192)
                        for sequence, offset in enumerate(chunk_offsets):
                            writer.session_message(
                                session_id=session_id,
                                data=writer.stream_object(
                                    data=message_type(
                                        type=ToolInvokeMessage.MessageType.BLOB_CHUNK,
                                        message=ToolInvokeMessage.BlobChunkMessage(
                                            id=id_,
                                            sequence=sequence,
                                            total_length=len(blob),
                                            blob=blob[offset : offset + 8192],
                                            end=False,
                                        ),
                                        meta=message.meta,
                                    ),
                                ),
                            )

                        # end the file stream
                        writer.session_message(
                            session_id=session_id,
                            data=writer.stream_object(
                                data=message_type(
                                    type=ToolInvokeMessage.MessageType.BLOB_CHUNK,
                                    message=ToolInvokeMessage.BlobChunkMessage(
                                        id=id_,
                                        sequence=len(chunk_offsets),
                                        total_length=len(blob),
                                        blob=b"",
                                        end=True,
                                    ),
                                    meta=message.meta,
                                ),
                            ),
                        )
                    else:
                        writer.session_message(
                            session_id=session_id,
                            data=writer.stream_object(data=message),
                        )
        else:
            writer.session_message(
                session_id=session_id,
                data=writer.stream_object(data=response),
            )

    @staticmethod
    def _get_remote_install_host_and_port(config: DifyPluginEnv) -> tuple[str, int]:
        """Get host and port for remote installation
        :param config: Dify plugin env config
        :return: host and port

        Returns:
            The return value.

        Raises:
            ValueError: If input values are invalid.
        """
        install_url = config.REMOTE_INSTALL_URL
        if install_url is not None:
            if ":" in install_url:
                url = URL(install_url)
                if url.host and url.port:
                    # for the url with protocol prefix
                    host = url.host
                    port = url.port
                else:
                    # for "host:port" format
                    split = install_url.split(":")
                    host = split[0]
                    port = int(split[1])
            else:
                msg = (
                    f"Invalid remote install URL {install_url}, which should "
                    'be in the format of "host:port"'
                )
                raise ValueError(
                    msg,
                )
        else:
            host = config.REMOTE_INSTALL_HOST
            port = config.REMOTE_INSTALL_PORT

        return host, port
