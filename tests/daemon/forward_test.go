package plugin_manager

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"testing"

	"github.com/langgenius/dify-plugin-daemon/internal/core/local_runtime"
	"github.com/langgenius/dify-plugin-daemon/internal/types/app"
	"github.com/langgenius/dify-plugin-daemon/pkg/entities/plugin_entities"
	"github.com/langgenius/dify-plugin-daemon/pkg/plugin_packager/decoder"
	"github.com/langgenius/dify-plugin-daemon/pkg/utils/routine"
	"github.com/stretchr/testify/require"
)

// Keep JSON number tokens: the daemon rejects 5.0 for an integer such as num_tokens.
func decodeForwardJSON(t *testing.T, data []byte, value any) {
	t.Helper()
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	require.NoError(t, decoder.Decode(value))
	require.ErrorIs(t, decoder.Decode(new(any)), io.EOF)
}

// Install the category-specific CLI archives and compare each response with the
// frames captured from the synchronous 0.11.1 Python process.
func TestAsyncSDKForwardActions(t *testing.T) {
	routine.InitPool(32)
	uv, err := exec.LookPath("uv")
	require.NoError(t, err)
	directory := os.Getenv("ASYNC_SDK_FIXTURES")
	data, err := os.ReadFile(filepath.Join(directory, "forward.json"))
	require.NoError(t, err)
	type actionCase struct {
		CaseID    string            `json:"case_id"`
		Invalid   map[string]any    `json:"invalid_request"`
		Request   map[string]any    `json:"request"`
		Output    []json.RawMessage `json:"output"`
		ErrorType string            `json:"error_type"`
		Missing   []string          `json:"missing"`
	}
	var groups map[string][]actionCase
	decodeForwardJSON(t, data, &groups)
	require.Len(t, groups, 8)
	seen := map[string]bool{}
	routes := map[[2]string]bool{}
	for _, cases := range groups {
		for i := range cases {
			c := &cases[i]
			kind, action := c.Request["type"].(string), c.Request["action"].(string)
			routes[[2]string{kind, action}] = true
			// Older archives contain one case per route.
			if c.CaseID == "" {
				c.CaseID = kind + "." + action
			}
			if c.Invalid == nil {
				c.Invalid = map[string]any{"type": kind, "action": action, "user_id": c.Request["user_id"]}
			}
			require.Equal(t, kind, c.Invalid["type"])
			require.Equal(t, action, c.Invalid["action"])
			require.NotEmpty(t, c.Missing)
			require.False(t, seen[c.CaseID], "duplicate case ID %s", c.CaseID)
			seen[c.CaseID] = true
		}
	}
	require.Len(t, routes, 38)
	workingDirectory := t.TempDir()
	requiredField := regexp.MustCompile(`(?m)^([^\s]+)\n  Field required `)
	for group, cases := range groups {
		t.Run(group, func(t *testing.T) {
			archive, err := os.ReadFile(filepath.Join(directory, group+".difypkg"))
			require.NoError(t, err)
			prepared, err := (&PluginManager{}).PreparePackage(archive, nil)
			require.NoError(t, err)
			require.Equal(t, "contract_"+group, prepared.Declaration.Name)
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
				PluginWorkingPath:          workingDirectory,
				PluginRuntimeBufferSize:    1024,
				PluginRuntimeMaxBufferSize: 5 << 20,
			}
			runtime, err := local_runtime.ConstructPluginRuntime(config, files)
			require.NoError(t, err)
			require.NoError(t, runtime.InitEnvironment(files))
			assertInstalledWheel(t, runtime.State.WorkingPath)
			startPlugin(t, runtime)
			var sessions []stdioSession
			for _, c := range cases {
				bad := listen(t, runtime, "invalid-"+c.CaseID)
				s := listen(t, runtime, "valid-"+c.CaseID)
				t.Run(c.CaseID, func(t *testing.T) {
					bad.t, s.t = t, t
					bad.send("request", c.Invalid)
					var problem plugin_entities.ErrorResponse
					bad.receive("error", &problem)
					require.Equal(t, c.ErrorType, problem.ErrorType)
					require.Contains(t, problem.Args["traceback"], c.ErrorType)
					var missing []string
					for _, match := range requiredField.FindAllStringSubmatch(problem.Message, -1) {
						missing = append(missing, match[1])
					}
					require.ElementsMatch(t, c.Missing, missing)
					var end json.RawMessage
					bad.receive("end", &end)
					require.JSONEq(t, "{}", string(end))
					sessions = append(sessions, bad)

					s.send("request", c.Request)
					for _, expected := range c.Output {
						var actual json.RawMessage
						s.receive("stream", &actual)
						var want, got any
						decodeForwardJSON(t, expected, &want)
						decodeForwardJSON(t, actual, &got)
						require.Equal(t, want, got)
					}
					s.receive("end", &end)
					require.JSONEq(t, "{}", string(end))
					sessions = append(sessions, s)
				})
			}
			// One instance reads stdout in order and calls each listener synchronously.
			// Its reply to a fresh session confirms it dispatched all preceding frames.
			barrier := listen(t, runtime, "contract-output-barrier")
			barrier.send("request", map[string]any{"type": "tool", "action": "invoke_tool", "user_id": "test"})
			barrier.receive("error", nil)
			barrier.receive("end", nil)
			for _, s := range sessions {
				select {
				case msg := <-s.queue:
					t.Errorf("extra %s after end for %s: %s", msg.Type, s.id, msg.Data)
				default:
				}
			}
		})
	}
}
