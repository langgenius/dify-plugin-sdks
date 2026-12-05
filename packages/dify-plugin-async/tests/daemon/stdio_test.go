package plugin_manager

import (
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/langgenius/dify-plugin-daemon/internal/core/io_tunnel/access_types"
	"github.com/langgenius/dify-plugin-daemon/internal/core/local_runtime"
	"github.com/langgenius/dify-plugin-daemon/internal/types/app"
	"github.com/langgenius/dify-plugin-daemon/pkg/entities/datasource_entities"
	"github.com/langgenius/dify-plugin-daemon/pkg/entities/model_entities"
	"github.com/langgenius/dify-plugin-daemon/pkg/entities/plugin_entities"
	"github.com/langgenius/dify-plugin-daemon/pkg/entities/tool_entities"
	"github.com/langgenius/dify-plugin-daemon/pkg/plugin_packager/decoder"
	"github.com/langgenius/dify-plugin-daemon/pkg/utils/routine"
	"github.com/stretchr/testify/require"
)

func TestAsyncSDKStdio(t *testing.T) {
	routine.InitPool(32)
	uv, err := exec.LookPath("uv")
	require.NoError(t, err)
	workingPaths := map[string]string{"default": t.TempDir(), "mirror": t.TempDir()}
	for _, category := range []string{"tool", "model", "drive"} {
		t.Run(category, func(t *testing.T) {
			archive, err := os.ReadFile(filepath.Join(os.Getenv("ASYNC_SDK_FIXTURES"), category+".difypkg"))
			require.NoError(t, err)
			prepared, err := (&PluginManager{}).PreparePackage(archive, nil)
			require.NoError(t, err)
			require.Equal(t, "async_"+category, prepared.Declaration.Name)

			for name, mirror := range map[string]string{"default": "", "mirror": "https://pypi.org/simple"} {
				t.Run(name, func(t *testing.T) {
					files, err := decoder.NewZipPluginDecoder(prepared.Package)
					require.NoError(t, err)
					t.Cleanup(func() { require.NoError(t, files.Close()) })
					config := &app.Config{
						PythonInterpreterPath:      os.Getenv("ASYNC_SDK_PYTHON"),
						UvPath:                     uv,
						PythonEnvInitTimeout:       120,
						HttpProxy:                  os.Getenv("HTTP_PROXY"),
						HttpsProxy:                 os.Getenv("HTTPS_PROXY"),
						NoProxy:                    os.Getenv("NO_PROXY"),
						PluginWorkingPath:          workingPaths[name],
						PipMirrorUrl:               mirror,
						PluginRuntimeBufferSize:    1024,
						PluginRuntimeMaxBufferSize: 5 << 20,
					}
					runtime, err := local_runtime.ConstructPluginRuntime(config, files)
					require.NoError(t, err)
					require.NoError(t, runtime.InitEnvironment(files))
					assertInstalledWheel(t, runtime.State.WorkingPath)
					startPlugin(t, runtime)
					switch category {
					case "tool":
						checkConcurrentTools(t, runtime)
					case "model":
						checkModelSchemas(t, runtime)
					case "drive":
						checkDrive(t, runtime)
					}
				})
			}
		})
	}
}

func checkModelSchemas(t *testing.T, runtime *local_runtime.LocalPluginRuntime) {
	t.Helper()
	request := map[string]any{
		"type": "model", "action": "get_ai_model_schemas", "provider": "local",
		"model": "chat", "model_type": "llm", "user_id": "test", "credentials": map[string]string{},
	}
	session := listen(t, runtime, "schema")
	session.send("request", request)
	var response model_entities.GetModelSchemasResponse
	session.receive("stream", &response)
	require.NotNil(t, response.ModelSchema)
	require.Equal(t, "chat", response.ModelSchema.Model)
	session.receive("end", nil)

	request["model_type"] = "text-embedding"
	unsupported := listen(t, runtime, "unsupported-model")
	unsupported.send("request", request)
	var problem plugin_entities.ErrorResponse
	unsupported.receive("error", &problem)
	require.Equal(t, "KeyError", problem.ErrorType)
	require.Equal(t, "<ModelType.TEXT_EMBEDDING: 'text-embedding'>", problem.Message)
	require.Contains(t, problem.Args["traceback"], "KeyError: "+problem.Message)
	unsupported.receive("end", nil)
}

func checkDrive(t *testing.T, runtime *local_runtime.LocalPluginRuntime) {
	t.Helper()
	request := map[string]any{
		"type": "datasource", "action": "invoke_online_drive_browse_files", "provider": "drive",
		"datasource": "files", "user_id": "test", "credentials": map[string]string{},
		"request": map[string]any{"prefix": nil},
	}
	browse := listen(t, runtime, "browse")
	browse.send("request", request)
	var raw json.RawMessage
	browse.receive("stream", &raw)
	var response datasource_entities.GetOnlineDriveBrowseFilesResponse
	require.NoError(t, json.Unmarshal(raw, &response))
	require.Len(t, response.Result, 1)
	require.NotNil(t, response.Result[0].Bucket)
	require.Equal(t, "test", *response.Result[0].Bucket)
	require.JSONEq(t, `{"result":[{"bucket":"test","files":[],"is_truncated":false}]}`, string(raw))
	browse.receive("end", nil)

	invalid := listen(t, runtime, "missing-prefix")
	request["request"] = map[string]int{"max_keys": 10}
	invalid.send("request", request)
	var problem plugin_entities.ErrorResponse
	invalid.receive("error", &problem)
	require.Equal(t, "ValidationError", problem.ErrorType)
	require.Contains(t, problem.Message, "request.prefix")
	invalid.receive("end", nil)

	// The Base64 response for this file fits in the daemon's default 5 MiB scanner.
	const size = (3 << 20) + 1
	request["action"] = "invoke_online_drive_download_file"
	request["request"] = map[string]string{"id": strconv.Itoa(size), "bucket": "test"}
	download := listen(t, runtime, "download")
	download.send("request", request)
	var file tool_entities.ToolResponseChunk
	download.receive("stream", &file)
	require.Equal(t, tool_entities.ToolResponseChunkTypeBlob, file.Type)
	require.Equal(t, map[string]any{"file_name": "data.bin", "mime_type": "application/octet-stream"}, file.Meta)
	encoded, ok := file.Message["blob"].(string)
	require.True(t, ok)
	content, err := base64.StdEncoding.DecodeString(encoded)
	require.NoError(t, err)
	require.Len(t, content, size)
	for offset, value := range content {
		if value != byte(offset) {
			t.Fatalf("unexpected byte at offset %d", offset)
		}
	}
	download.receive("end", nil)
}

func assertInstalledWheel(t *testing.T, workingPath string) {
	t.Helper()
	python := filepath.Join(workingPath, ".venv", "bin", "python")
	probe := `import json, socket, sys, threading
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile
plugin = Path(sys.argv[1])
assert Path(sys.prefix).samefile(plugin / ".venv")
original = socket.socket, threading.Lock
import dify_plugin_async
assert original == (socket.socket, threading.Lock)
assert find_spec("gevent") is None and find_spec("dify_plugin") is None
installed = distribution("dify-plugin-async")
assert installed.locate_file("dify_plugin_async/__init__.py").samefile(dify_plugin_async.__file__)
url = urlsplit(json.loads(installed.read_text("direct_url.json"))["url"])
wheel = Path(unquote(url.path))
assert url.scheme == "file" and wheel.is_file() and wheel.parent.samefile(plugin)
with ZipFile(wheel) as archive:
    for name in archive.namelist():
        if name.startswith("dify_plugin_async/") and not name.endswith("/"):
            assert archive.read(name) == installed.locate_file(name).read_bytes(), name
`
	output, err := exec.Command(python, "-I", "-c", probe, workingPath).CombinedOutput()
	require.NoError(t, err, string(output))
}

func startPlugin(t *testing.T, runtime *local_runtime.LocalPluginRuntime) {
	t.Helper()
	ready := make(chan error, 1)
	var once sync.Once
	runtime.AddNotifier(&local_runtime.PluginRuntimeNotifierTemplate{
		OnInstanceReadyImpl: func(*local_runtime.PluginInstance) { once.Do(func() { ready <- nil }) },
		OnInstanceLaunchFailedImpl: func(_ *local_runtime.PluginInstance, err error) {
			once.Do(func() { ready <- err })
		},
	})
	runtime.ScaleUp()
	require.NoError(t, runtime.Schedule())
	t.Cleanup(func() { runtime.Stop(false) })
	select {
	case err := <-ready:
		require.NoError(t, err)
	case <-time.After(20 * time.Second):
		t.Fatal("waiting for the plugin heartbeat")
	}
}

type stdioSession struct {
	t       *testing.T
	runtime *local_runtime.LocalPluginRuntime
	id      string
	queue   chan plugin_entities.SessionMessage
}

func listen(t *testing.T, runtime *local_runtime.LocalPluginRuntime, id string) stdioSession {
	t.Helper()
	listener, err := runtime.Listen(id)
	require.NoError(t, err)
	t.Cleanup(listener.Close)
	session := stdioSession{t, runtime, id, make(chan plugin_entities.SessionMessage, 8)}
	listener.Listen(func(msg plugin_entities.SessionMessage) { session.queue <- msg })
	return session
}

func (s stdioSession) send(event string, data map[string]any) {
	s.t.Helper()
	frame, err := json.Marshal(map[string]any{"event": event, "session_id": s.id, "data": data})
	require.NoError(s.t, err)
	action, _ := data["action"].(string)
	require.NoError(s.t, s.runtime.Write(s.id, access_types.PluginAccessAction(action), frame))
}

func (s stdioSession) receive(kind string, out any) {
	s.t.Helper()
	select {
	case message := <-s.queue:
		require.Equal(s.t, kind, string(message.Type), string(message.Data))
		if out != nil {
			require.NoError(s.t, json.Unmarshal(message.Data, out))
		}
	case <-time.After(5 * time.Second):
		s.t.Fatalf("waiting for %s from %s", kind, s.id)
	}
}

func checkConcurrentTools(t *testing.T, runtime *local_runtime.LocalPluginRuntime) {
	t.Helper()
	left, right, stop := listen(t, runtime, "left"), listen(t, runtime, "right"), listen(t, runtime, "stop")
	call := func(s stdioSession, params map[string]string) {
		s.send("request", map[string]any{
			"type": "tool", "action": "invoke_tool", "tool": "lookup", "provider": "store",
			"user_id": "test", "credentials": map[string]string{}, "tool_parameters": params,
		})
	}
	reverse := func(s stdioSession, invocation map[string]any) {
		require.Equal(t, "storage", invocation["type"])
		s.send("backwards_response", map[string]any{
			"backwards_request_id": invocation["backwards_request_id"], "event": "response",
			"message": "", "data": map[string]string{"data": hex.EncodeToString([]byte(s.id))},
		})
	}
	assertText := func(s stdioSession) {
		var result map[string]any
		s.receive("stream", &result)
		require.Equal(t, map[string]any{"text": s.id}, result["message"])
	}
	for _, cancel := range []bool{false, true} {
		call(left, map[string]string{"key": "a"})
		call(right, map[string]string{"key": "b"})
		var a, b map[string]any
		left.receive("invoke", &a)
		right.receive("invoke", &b)
		require.NotEqual(t, a["backwards_request_id"], b["backwards_request_id"])
		if cancel {
			call(stop, map[string]string{"cancel": "left"})
			var problem plugin_entities.ErrorResponse
			left.receive("error", &problem)
			require.Equal(t, "CancelledError", problem.ErrorType)
			stop.receive("stream", nil)
			stop.receive("end", nil)
		} else {
			reverse(right, b)
			reverse(left, a)
			assertText(left)
		}
		left.receive("end", nil)
		if cancel {
			reverse(right, b)
		}
		assertText(right)
		right.receive("end", nil)
	}
}
