# Dify Plugin SDK 原生异步运行时方案

2026-12-15 更新。异步 SDK 已从与发布版 0.11.1 一致的 `origin/main` 独立实现，当前本地候选为 `dify-plugin-async==0.12.0a1`。
此前的同步 HTTPX2 探索提供了需要对照的行为，运行时、HTTP 实现和插件用例在独立包中重写。[同步探索 PR #415](https://github.com/langgenius/dify-plugin-sdks/pull/415)
已在四个发布标签的 daemon 上安装并运行 Tool、模型和网盘的独立插件包；镜像与宿主测试的范围见 §11.6、§11.7。
§11.6 记录 11 月冻结包的产品验收，§11.7 记录 12 月的协议复查，§11.8 记录依赖下限及安装验证，§11.9 记录完整正向动作的对照结果。
§11.16 记录本轮安装包的协议、产品、性能和发布检查。
插件作者迁移模型钩子和反向调用时，参见[当前接口和示例](../packages/dify-plugin-async/README.md)。

**可行性有一个已复现的产品限制。** 对同一组在线网盘下载分块，Dify 1.20.0 能还原文件，1.17.1、1.18.0 和 1.19.0 的 Pipeline 却会返回成功且 `file=None`。
第 3.2 节给出保留旧版合法下载的策略和发布条件。
当前 Linux stdio 实现覆盖发布版全部 38 个正向动作。
本轮 wheel 已通过 0.11.1 插件进程的协议对照、daemon 0.6.17 本地安装和 Dify 1.20.0 配套 daemon 0.6.15 的产品验收。
0.6.10 的管理 API 能发起其中 37 个动作，OAuth 撤销的版本要求见 §11.9。
真实 Dify 产品侧已验证新旧 Tool 双向互调、存储、LLM 和在线网盘。
已实现 TCP、Serverless HTTP 和 Session 的 App、工作流节点、摘要与非 LLM 模型接口。
Linux 本地持续负载对照通过。正式发布仍受 9 项 TLS 失败阻断，目标 Serverless 平台也需独立部署验证。

## 1. 出发点与明确要求

### 1.1 最初要解决的问题

调研始于 2026-10-12 对 SDK 同时直接依赖 Requests 和 HTTPX 的追问。
两套客户端分别服务不同调用路径，证书、代理、认证、响应与异常处理存在不同默认行为，维护和重构必须理解完整链路。
项目负责人希望长期统一到 HTTPX2，并整理相关内部代码；同时已经明确计划将运行时从 gevent 彻底迁移到 asyncio。
起点是 HTTP 依赖与执行模型的整体整理，并要求以充分、有效的测试保障后续改动。

HTTPX2 在本文始终指 Python 依赖包 `httpx2`。
2026-11-02 已明确纠正过将它理解为“强制启用 HTTP/2 协议”的表述；HTTP 协议版本继续按实际调用合同处理。

gevent 在受检 SDK 中承担运行时基础设施的职责。
导入 `dify_plugin` 会执行全局 monkey patch，影响 socket、线程、锁和等待行为；stdio、TCP 和 serverless 还直接使用 gevent 的读取、socket/select、Greenlet 和 WSGI server。
移除 gevent 会同时改变请求调度、反向调用等待、流消费、连接和关停，不能只替换依赖声明或删除导入。
因此本次方案覆盖插件 hook、executor/router、Session、传输和 HTTP 的完整调用链。

最初设想分版本完成 HTTP 迁移与 asyncio 迁移，2026-11-02 将 HTTPX2 的破坏性接口变化和移除 gevent 一并安排到 0.12 候选方向。
此前的同步 HTTPX2 分支用于验证客户端迁移及兼容边界，完整异步运行时仍须按本文实施。

### 1.2 项目负责人明确提出的要求

下表按对话中最终确认的口径整理，保留日期用于追溯要求的来源。
后续方案调整应继续满足这些要求；较早提出的宽泛适配范围，以 2026-11-11 明确收紧后的组件边界为准。

| 要求 | 本次采用的口径 | 明确日期 |
| --- | --- | --- |
| 全面原生异步 | SDK 整体迁到 asyncio，移除 gevent；插件开发接口采用原生 async/await，允许这部分发生破坏性变化。 | 10-12、11-02、11-09 |
| 统一 HTTP 生态 | 使用 HTTPX2 的原生客户端、响应、流和异常，不要求新插件继续复用旧 Requests/HTTPX 接口或数据类型；必要时调整相关依赖。 | 11-02 |
| 正常使用兼容 | 正常 HTTP 行为、关键产品接口和基本功能保持兼容；完整结果、消息、文件及关键调用链不能因迁移受损。 | 11-02、11-09、11-11 |
| 新旧插件双向可用 | 支持范围内的旧产品能安装并使用新插件，新产品也能安装并使用旧插件，同一部署允许混跑。 | 11-09、11-11 |
| 控制组件范围 | 主要改动 SDK 和升级后的插件；允许有限、必要的 daemon 配套；本次不直接修改 Dify 主产品的核心代码接口。 | 11-02、11-11 |
| 允许修正历史细节 | 错误、超时、重试、转换等原有不合理行为可以有针对性地修正，必须说明依据并验证正常使用不回归。 | 11-09 |
| 采用彻底而简洁的重构 | 允许修改完整调用链，优先解决共同根因、复用原生机制、删除无用依赖，避免持续叠加补丁与兼容包装。 | 10-12、11-02 |
| 测试先提供保障 | 结合上下游实际代码补强测试及边界覆盖，核查断言的实际有效性；不能为提高覆盖率降低质量或掩盖原有代码问题。 | 10-12、10-13、11-02 |
| 结论需要交叉验证 | 追踪到函数、调用方和依赖库实现；多角度审查后使用独立上下文复核，必要时做临时 PoC，核实审查意见是否成立。 | 10-12 起多轮确认、11-11 |
| 官方插件由负责人升级 | 官方插件后续逐个完整迁移，由项目负责人安排；不以批量迁移完成作为本次 SDK 发布条件。 | 11-09 |
| 上游缺陷由上游解决 | HTTPX2/HTTPCore2 的 TLS 清理与连接池缺陷预期在发布前由上游修复，SDK 不增加补偿性包装或 monkey patch。 | 11-17 |
| daemon 安装历史问题延期 | requirements 的适用范围与镜像配置差异单独开 issue 并指派负责人，后续处理，本次不修。 | 11-20 |
| 保留单一完整草案 | 汇总出发点、要求、结论、简要重要过程和最终方案，清理临时产物与中间文档，作为后续工作的基础。 | 11-11、11-20 |

允许 Python 接口变化与要求产品兼容同时成立：升级的新插件适配新 SDK，原样旧插件继续使用匹配的同步 SDK，两者通过现有产品协议共存。
纯数据构造和小型计算继续使用同步函数；确实阻塞的依赖有明确的执行与资源边界，见第 5、6 节。
本方案不要求把所有同步逻辑改成协程，也不依赖在同一进程里同时运行两套插件 API。

### 1.3 调研形成的方案选择

独立分发与导入名、Dify 兼容下限、ASGI 接入方式及具体资源管理方案，是为满足上述要求形成的设计选择。
项目负责人授权选择一个不过旧的兼容下限，本轮采用 Dify 1.17.1；这不是其直接指定的版本号。
`dify-plugin-async` / `dify_plugin_async` 是工作名称，具体名称、依赖版本、支持平台和容量参数须在实施前确认。
本轮没有确认具体吞吐提升比例或延迟目标，性能收益须由同环境对照测试证明。

## 2. 调研结论与成立条件

安装和调用的既有协议足以开展 SDK 重构，基础使用可在第 3.1 节的原配组合上逐项验证。
线上行为以发布版的插件输出和对应 Dify 消费者为准。

| 调研结论 | 对最终方案的影响 |
| --- | --- |
| gevent 影响整个进程的执行与等待行为。 | 同时迁移插件接口、请求调度、Session、三个 transport 和资源生命周期，保持可追踪的所有权与关闭顺序。 |
| 旧插件广泛使用允许后续版本的 SDK 范围，单靠新版 daemon 的版本限制不能保护旧部署。 | 异步 SDK 独立发行并使用独立导入名，旧分发继续保持同步合同。 |
| Python 接口可以升级，而正常业务协议应保持稳定。 | 新插件修改 await、异步迭代和依赖；daemon/Dify 继续识别已有注册、请求、返回及文件格式。 |
| daemon 能转发网盘分块，能否得到文件取决于下游 Pipeline。 | 同时断言节点得到文件、内容逐字节相等、元信息完整。对旧产品保留可传输的单帧。 |
| 共享读取、回包路由和输出排队会把单请求阻塞扩散到其他请求。 | SDK 的接纳、队列、字节与清理有界；daemon 的既有瓶颈作为基线，不因本次迁移加剧。 |
| 产品 stop 不一定在静默等待中及时传到 SDK，新增 cancel 事件也不被旧端天然接受。 | 保持产品既有停止行为；本地取消与连接清理单独验收；增强协议需双方确认，并可独立交付。 |
| Requests 与 HTTPX 的默认认证、CA 和代理政策不同。 | 按已发布调用路径验证迁移，统一网络实现时保留各路径应有的业务与安全行为。 |
| 安装成功、分发名正确或本地 PoC 通过，都不足以证明完整部署兼容。 | 在原配镜像、最终插件包、实际 serverless 构建器和持续负载下完成交付验收。 |
| 最近独立复核提出的 TLS 池清理与 requirements 选择问题已有明确处理决定。 | TLS 跟踪上游修复；daemon 历史选择规则延期到 #860，本次不增加 SDK 兜底实现。 |

旧产品安装新包、新产品安装旧包及混跑仍是最终交付要求，当前证据只证明方案的可行路径和具体风险边界。
第 3—10 节描述最终方案与验收，第 11 节保留必要的调研证据，第 12 节列出后续必须确认的事项。

## 3. 交付目标与范围

新 SDK 使用原生 `asyncio` 执行业务，迁移插件入口、Session、HTTP、文件和流的生命周期，移除 gevent 及导入时 monkey patch。
改动限定在 SDK、插件和有限的 daemon 配套，Dify 主产品的 API、业务执行链、任务停止机制及数据模型保持现有合同。
支持范围内的旧产品和原配 daemon 可以安装新异步包，新产品和 daemon 可以安装旧同步包；同一部署也可以混跑两种插件。
各包使用与源码匹配的 SDK、依赖环境和进程，兼容承诺不要求两套 Python 接口在同一进程中混用。
正常 HTTP 行为、业务参数、产品功能、消息格式及合法长流继续可用。
新 SDK 的 Python 接口采用 `await`、异步迭代和显式关闭作用域。

| 组件 | 交付范围 |
| --- | --- |
| SDK | 插件接口、executor/router、Session 与反向调用、stdio/TCP/serverless、HTTP、文件、上下文、容量、取消、关闭及打包。 |
| 插件 | 新包迁移导入名、异步 hook、Session 调用及依赖；最终包携带一致的声明、锁和 requirements。 |
| daemon | 复用现有安装、启动和业务协议；可增加新发行包识别、预热及配对校验，并局部修复由新并发暴露的兼容回归。 |
| Dify | 作为既有协议和功能的验收对象；本次交付不包含核心代码修改。 |
| 开发与验证 | 异步接口说明、模板、最小测试插件、兼容回归、真实安装与混跑、负载和回退验收。 |

官方插件的源码、依赖、测试和发布升级由项目负责人逐个完成，其数量、排期和完成度不作为 SDK 发布条件。
新增取消协议和 daemon 全面调度重构作为可独立交付的增强；基础兼容不能依赖它们已经部署。
若某项承诺只能通过修改 Dify 核心实现，应收回该承诺或另立项目，不将它隐含进本次验收。
发布以完整候选的验收结果为依据；当前计划不代表异步实现、新旧包共存或性能收益已经通过验证。

### 3.1 兼容范围

本轮选定 Dify 1.17.1 为兼容下限，已核对到最新正式版 1.20.0。
每行都要安装原样同步包和新异步包，分别调用后再混跑。
各产品使用该版本 Compose 指定的 daemon。

| Dify 与 Compose 来源 | 原配 daemon 镜像版本 | 在线网盘 Pipeline 消费分块的实测结果 |
| --- | --- | --- |
| [1.17.1](https://github.com/langgenius/dify/blob/1.17.1/docker/docker-compose.yaml) | `0.6.10-local` | 分块透传，节点成功，文件为空。 |
| [1.18.0](https://github.com/langgenius/dify/blob/1.18.0/docker/docker-compose.yaml) | `0.6.10-local` | 分块透传，节点成功，文件为空。 |
| [1.19.0](https://github.com/langgenius/dify/blob/1.19.0/docker/docker-compose.yaml) | `0.6.14-local` | 分块透传，节点成功，文件为空。 |
| [1.20.0](https://github.com/langgenius/dify/blob/1.20.0/docker/docker-compose.yaml) | `0.6.15-local` | 在网盘下载路径重组分块，完整性校验通过后产出 blob。 |

表内结果描述取得有效凭据后负责下载和重组的消费者。
§11.3 记录消费者回放，§11.6 另列公开 Pipeline、后台 worker 与签名文件下载的结果。
如交付配套 daemon，还要在上述产品分别验证冷安装、环境重建、混跑和回退。

基础使用包括安装、启动、注册、凭据校验、已支持的正向和反向调用、流与非流结果、文件、正常结束和错误返回。
按每类插件在对应产品原本支持的功能验收，不能以“边缘偏差”接受安装失败、常用调用失败、结果丢失或凭据泄漏。
错误文案、日志时序等不影响结果的小差异可记录；停止与超时至少保持该版本的既有行为。
异步迁移包沿用原有 manifest、模型 feature 和参数类型，不因运行时升级添加必需的新业务能力或统一抬高 `minimum_dify_version`。
确有新业务能力的插件单独声明最低产品版本；不得用该声明规避表内基础插件在旧部署上的验收。

### 3.2 在线网盘文件的兼容边界

SDK 0.11.1 的 `invoke_online_drive_download_file` 对原始字节数 **小于或等于 3 MiB** 的 blob 发一条消息。
超过该值时，每 8192 字节发一条 `blob_chunk`，同一文件共用 ID，序号从 0 开始，每块携带总长度和元信息，最后另发空块并标记 `end=true`。
Tool 对任意大小的 blob 使用分块，Agent 和在线文档内容继续使用各自的单条 blob。[SDK 输出实现](https://github.com/langgenius/dify-plugin-sdks/blob/v0.11.1/src/dify_plugin/plugin.py)

3 MiB 是 SDK 切换格式的阈值。
daemon 默认 stdio 单行上限为 5 MiB，计算的是编码后整行，含 base64、元信息和信封。
例如 3 MiB + 1 字节在本次旧格式样本中占 4,194,480 字节，加换行仍可传递。如果一律按新阈值分块，旧产品会丢失这个原本能下载的文件。
1.20.0 的 Pipeline 会校验顺序、总长度和结束块，且受产品 `PLUGIN_MAX_FILE_SIZE` 限制，默认 50 MiB。[daemon 行限制](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.15/internal/core/local_runtime/instance.go) · [Dify 合并逻辑](https://github.com/langgenius/dify/blob/1.20.0/api/core/plugin/utils/chunk_merger.py) · [产品限额](https://github.com/langgenius/dify/blob/1.20.0/api/configs/feature/__init__.py)
1.18.0 起产品 inner API 另有反向 Datasource 路径，它直接转发下载消息。
当前 SDK 的 `InvokeType` 没有对应的反向入口。[产品反向调用](https://github.com/langgenius/dify/blob/1.18.0/api/services/plugin/datasource_backwards_invocation.py) · [SDK 调用类型](https://github.com/langgenius/dify-plugin-sdks/blob/v0.11.1/src/dify_plugin/core/entities/invocation.py)

实施时按接收端和传输作以下选择。

| 已知条件 | 发送和验收 |
| --- | --- |
| 已确认是能重组网盘分块的产品路径 | 沿用 0.11.1 的 3 MiB 阈值，分别验证恰好达到阈值、多 1 字节和 7 MiB。少终块须报错。 |
| 旧端或能力未知，完整 blob 能放入该方向的一帧 | 发单条 blob。按实际序列化字节和分隔符核算空间，验证文件内容、文件名和 MIME。自定义帧上限也按实际部署取值。 |
| 单帧放不下且无法确认下游能重组 | 在发送第一块前向调用方返回明确错误。前三个产品版本在默认配置下无法用这两种格式交付这类文件。 |

当前 SDK 的请求与 Session 没有声明 Pipeline 重组能力，daemon 能解析 `blob_chunk` 也不能证明产品会生成文件。
0.6.14/0.6.15 的本地启动器只转交指定环境变量，产品版本和 stdio 上限不在名单中。0.6.10 则继承进程环境。[0.6.10 启动器](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.10/internal/core/local_runtime/subprocess.go) · [0.6.15 启动器](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.15/internal/core/local_runtime/subprocess.go)
部署者在 API 和 Pipeline worker 均升级后，可在已验证的网盘凭据上显式启用分块，缺省行为见上表。
Dify 1.20.0 的凭据服务已实际保存该值，草稿 API 与已发布 worker 均将它传给插件，同一归档成功交付了 7 MiB 文件。
凭据经过真实云供应商 OAuth 刷新后是否保留该值，仍需针对使用该配置的网盘逐一验证。
要让同一包自动识别新端，还需要能区分消费者的信号。相同请求和相同文件大小在上述版本上有不同结果。[SDK 下载调用入口](https://github.com/langgenius/dify-plugin-sdks/blob/v0.11.1/src/dify_plugin/core/plugin_executor.py)
如果同一基础包无法在原配 1.20.0 得到 7 MiB 文件，或旧版丢失原本可传的单帧文件，这项兼容承诺仍阻断发布。[旧版消费路径](https://github.com/langgenius/dify/blob/1.19.0/api/core/datasource/datasource_manager.py) · [1.20.0 消费路径](https://github.com/langgenius/dify/blob/1.20.0/api/core/datasource/datasource_manager.py)

## 4. 技术决策

| 决策 | 实施要求 |
| --- | --- |
| 执行模型 | 每个插件进程使用一个 asyncio 事件循环，请求任务拥有自己的 Session 和资源。 |
| 入口 | `Plugin` 构造只加载配置、声明和对象；`Plugin.run()` 调用一次 `asyncio.run(plugin.serve())`，已有循环的宿主使用 `await plugin.serve()`。 |
| HTTP | 使用原生 HTTPX2 `AsyncClient`、响应类型及 HTTPCore2 异步池，通过公开扩展点实现所需 transport/backend。 |
| serverless | Uvicorn 与薄 ASGI adapter 接入同一循环，服务与客户端在 startup/shutdown 中创建和关闭。 |
| 阻塞操作 | 仅把确实阻塞循环的计算、文件或依赖调用放入有界执行器，按底层工作实际结束释放容量。 |
| 发行与导入 | 异步 SDK 使用独立分发名及 Python 导入名，工作名为 `dify-plugin-async` / `dify_plugin_async`；名称在阶段 A 确认，不表示已经注册或发布。 |
| 兼容边界 | `dify-plugin` / `dify_plugin` 保持同步合同，破坏该合同的异步版本不发布到原分发名；两类包通过既有协议共存。 |
| 依赖与平台 | Python 最低版本保持 3.12，CI 覆盖 3.12/3.13；具体依赖版本及承诺支持的平台在阶段 A 固定。 |

复用现有 Session 上下文、模型工厂、消息实体、序列化和测试设施。
纯数据构造与小型计算保持同步；可能联网的完整调用链必须传播异步契约。
HTTPX2 的包名不决定是否使用 HTTP/2 协议。

### 4.1 运行链路与资源归属

```mermaid
flowchart LR
    D["Dify：既有业务与 API"] --> P["daemon：安装、注册与调用协议"]
    P --> S["旧插件进程：同步 SDK"]
    P --> A["新插件进程：asyncio SDK"]
    A --> E["executor / router：每请求 Session"]
    E --> H["HTTPX2 AsyncClient：供应商请求"]
    E --> B["Session 反向调用：既有 daemon / Dify 协议"]
```

新插件进程拥有事件循环、共享读取与输出任务和 transport；复用的进程级客户端也由进程统一创建和关闭。
每个请求任务拥有 Session、反向等待项、供应商响应及其取得的子流，在同一请求上下文内完成消费和关闭。
共享读取负责分发，不在读取路径等待单个业务任务；输出由唯一 writer 排序并保持帧完整。
正常结束、异常、取消和断连都沿资源所有权回收，具体容量和关停规则见第 6 节。

## 5. 插件接口与资源所有权

### 5.1 接口覆盖

标量 I/O 钩子使用协程，流式钩子返回可关闭的 `AsyncGenerator[T, None]`。
`Registration.dispatch` 把 daemon 动作交给对应注册表，再由 SDK 的公共入口调用插件钩子。
模型插件实现 `_invoke(self, request)`，轮询和多模态分别实现专用钩子。
SDK 统一处理参数准备、价格快照、流关闭与异常转换。
`prepare_request` 是同步钩子，OpenAI 兼容适配器在实际请求、计数和凭据校验前调用它。
各钩子的参数类型和反向调用示例见[插件迁移指南](../packages/dify-plugin-async/README.md)。

| 接口 | 迁移要求 |
| --- | --- |
| Tool、Agent | Tool 每块至多 8192 字节，最后发送独立空结束块。Agent 直接创建的 blob 保持内联。转发工具分块时按实际帧上限拆分，同一文件连续编号，并把结束块携带的数据提前发出。 |
| LLM | 公共出口保持 chunk 语义，保留 `stream` 参数；`stream=False` await 非流供应商结果并按原合同输出 chunk，流模式消费并关闭异步子流；保留 structured output、usage、tool calls、停止词与多模态结果。 |
| TTS | 异步字节流，一次性音频可 yield 一段；保留音频内容、顺序、hex 编码及可选 MIME。 |
| Embedding、Rerank、Moderation、Speech2Text | await 完整结果，覆盖批次、多模态入口、校验、上传文件与临时文件。 |
| 模型轮询 | start/check await 状态结果，保留后台任务提交和轮询的业务语义。 |
| 凭据、OAuth、动态选项及元数据 | 覆盖所有 provider、授权与撤销、动态参数，以及可能联网的 token count、voices、schema 等 hook 和 Protocol。 |
| Datasource | 分页与列表 await，抓取、内容和下载使用异步消息流。在线文档保留原有 blob，在线网盘按第 3.2 节选择格式。 |
| Trigger | dispatch、event、订阅增删刷新 await，保留签名校验、回调状态和响应序列化。 |
| Endpoint | await handler，body 接纳 bytes 或可关闭的异步字节流，响应对象和 body 各自完成关闭。 |

检查元数据调用的所有上层 helper，包括价格、模型模式、参数规则、轮询支持、语音与 MIME、embedding 限制。
只有整条调用链纯计算时，相关 helper 才保留同步签名。
模型实例继续按请求创建，隔离凭据、计时字段和可变状态。
provider 中共享的模型 schema 作为只读声明；新建模型实例本身不能隔离它引用的可变声明对象。
保留默认凭据校验 `{result: true}` 与显式详细结果、旧 runtime parameters action，以及 OAuth callback/refresh 各自的字段合同。

迁移 OpenAI 兼容层时以正式版的断言验收：已有输出的流若在 `[DONE]` 或有效 `finish_reason` 前遇到 EOF，调用须失败；非流聊天结果允许无正文但含有效 tool call。
Embedding 按输入数核对条数，按提供的 index 还原次序，并校验跨批维度及有限数值。
本地 token 估算沿用 `encode_ordinary` 对特殊标记文本的处理和现有分段策略，将耗时的分词提交给有界执行器。[模型修订与回归](https://github.com/langgenius/dify-plugin-sdks/commit/99ada637157ca9d581c48acdb09eac0165766cfc)

### 5.2 Session 与 File

反向 LLM 调用由 `LLMInvocation` 表达输入。
`complete` 发送 `stream=false`，读到结束后返回完整结果。
`stream` 发送 `stream=true`，使用 `async with` 管理读取范围。
两条路径都根据 `structured_output_schema` 选择普通或结构化调用，空对象也是有效的 schema。

```python
from dify_plugin_async import LLMInvocation, LLMResult, LLMResultChunk, Session


async def completion(session: Session, request: LLMInvocation) -> LLMResult:
    return await session.model.llm.complete(request)


async def first_chunk(
    session: Session, request: LLMInvocation
) -> LLMResultChunk | None:
    async with session.model.llm.stream(request) as chunks:
        return await anext(chunks, None)
```

反向 Tool 调用使用 `async with session.tool.stream(request) as messages`。
`ToolInvocation.provider_type` 指明工具类型，显式传入的空凭据 ID 会原样发出。
首次迭代时才登记等待项并发送请求，提前返回或取消会立即释放未消费的回包和字节额度。
`session.storage` 的标量方法在读取第一条结果后关闭反向流。
`InputFile.read()` 只缓存完整的下载结果，`session.file.upload()` 依次获取签名地址和上传文件。
其他反向服务的交付范围见第 3 节。

### 5.3 关闭与上下文

请求任务在同一 `use_session(session)` 作用域内完成调用、消费、生成器关闭和 ContextVar token reset。
每层包装器负责关闭自己取得的子流，包括首块预读、structured output、思考内容处理和输出转换。
资源关闭使用供应商提供的上下文管理器或 `aclosing`，提前 break、异常和取消均走同一关闭路径。
未开始迭代的异步生成器执行 `aclose()` 时不会进入生成器体。HTTP 响应应在流体内的 `async with client.stream(...)` 获取；若必须提前获取，返回值的 `aclose()` 必须能直接关闭该响应。
验收分别覆盖拿到流后零次迭代、只读一块和读到结尾。[Python 异步生成器](https://docs.python.org/3.12/reference/expressions.html#asynchronous-generator-iterator-methods) · [同一上下文内关闭](https://docs.python.org/3.12/library/contextlib.html#contextlib.aclosing)
`get_current_session()` 在请求作用域之外返回 `None`。
阻塞操作使用提交时复制的上下文，复用同一线程的请求相互隔离。
关闭验证保留子流强引用，避免依赖引用计数析构而误判提前返回已完成资源回收。

请求级取消在当前会话发送终止帧后结束，其他会话可继续使用该连接。
取消整个 `Plugin.serve()` 时，调用方在清理完成后收到 `CancelledError`。
如果断管发生在 HTTP 响应的 `aclose()` 期间，AnyIO 的屏蔽作用域保护原任务中的清理，`Session.close()` 负责启用关停期限。
持有 ContextVar token 的生成器在原任务中关闭；只有与该上下文无关的底层资源关闭可以交给独立清理任务，并在预算内等待完成。
执行器容量按底层 Future 完成释放；等待任务被取消后，仍在使用的 STT 临时文件、上传源和上下文继续存活到真实工作结束。
需要硬终止的任务依靠可取消的依赖或进程监管；关停验收同时覆盖不合作的插件和仍在执行的线程。

## 6. 调度、传输、容量与超时

### 6.1 共享读取与请求隔离

共享 reader 持续解析和路由输入，接纳新请求、投递反向回包和控制消息时均不得等待业务配额或某个 session 的满队列。
业务名额用尽时立即产生拒绝，独立任务发送终止帧，共享读取继续投递在途请求的反向回包。
若整个输出管道受阻且拒绝队列已满，读取下一条输入前须等队列腾出空间，才能同时保证有界内存和已接收拒绝的交付。
输出缓冲持续一个 `SHUTDOWN_TIMEOUT` 窗口都没有减少时关闭连接，缓慢但有进展的输出可以继续。
请求自己的异常由该请求处理；请求内并发操作使用局部 `TaskGroup`，连接级失败才终止该连接的所有请求。

反向调用按 `(连接代次, session_id, backwards_request_id)` 路由，先登记等待项再发送。
结束、错误、取消、超时和断连均撤销等待项，晚到回包不得投递给重连后的请求。
回包队列满时终止受影响的 session，并完成对应资源清理。

输出使用唯一 writer 保证帧完整和 session 内顺序，覆盖 session、启动声明、heartbeat 与 SDK 日志，限制单 session 与进程总积压字节，并验证 session 间公平性。
旧 daemon 的共享分发与队列沿用其既有实现，SDK 的有界保证只覆盖自己拥有的资源。
在相同负载下检查新 SDK 是否加剧 daemon 阻塞或资源增长；出现回归时限制 SDK 接纳/输出或做局部 daemon 修补，并重新验证原配旧端。
原配旧端无法通过基础验收时阻止发布，不能以替换它的 daemon 绕过该组合。
若交付 daemon 分发增强，则让关闭回调离开共享读取路径，限制 session 数、队列和总缓存，避免逐消息无限创建 goroutine；该增强不作为旧端基础调用的前提。

### 6.2 连接与关停

stdio 使用异步 pipe，TCP 使用 asyncio streams/protocol，保留分片 UTF-8、换行解析和完整帧语义。
逐 transport、逐方向冻结合法帧上限，覆盖现有配置允许的大小以及 Endpoint hex 膨胀后的正常大帧。
实现显式设置读取限制，不能直接采用 asyncio 的 64 KiB 默认值或原型容量。

TCP 完成既有握手、声明和注册后才开放业务，状态锁内只做状态更新，避免持锁等待网络与重入自锁。
重连清理旧等待项、重新确认能力，并阻止自动重放可能已执行的业务调用。

接受本地取消时立即关闭该 Session 的反向入口，唤醒等待回包的调用，并停止发送该请求后续的业务输出，见 §12.2。
输入 EOF 时停止接纳，对全部活动请求执行相同的取消并等待任务退出。
stdout 仍可写时送完已接纳的拒绝和请求终止帧，随后关闭 transport 与客户端。
业务异常保留 `error → end` 语义，`end` 表示终止；连接不可写时按连接失败结束，控制写入和清理都有独立时限。
0.11.1 对插件执行被中断已有回归测试。迁移时在最外层请求任务区分可写通道上的执行中断与调用方已经断开，前者只写一次错误和一次结束，后者直接回收，均须释放 worker 配额并能接受下一次调用。[运行时中断修订](https://github.com/langgenius/dify-plugin-sdks/commit/8ae50c7a8d53915303ffb4fad0902e4114720ad8)
管道或 TCP 对端完全停读时须保证内存有界和进程可由监管回收。
Python 3.12 的实现使用该版本已有的队列与流能力。

### 6.3 配置与计时口径

| 项目 | 定义和兼容要求 |
| --- | --- |
| 业务并发 | stdio 同时检查任务数 `MAX_WORKER` 和活动请求的输入总字节 `MAX_ACTIVE_REQUEST_BYTES`，任务结束后释放两项额度。 |
| 阻塞工作容量 | 限制实际工作及提交队列，独立于业务并发，避免把旧 worker 数直接转换为原生线程数。 |
| 缓冲 | 同时限制单帧、单 session 和进程总字节，正常排队能力由负载对照确定。 |
| HTTP timeout | 保留 connect、read idle、write 和 pool 的各自语义，read idle 统计实际字节读取间隔。 |
| 业务进度空闲 | 统计有效业务记录的间隔，按调用模式决定启用条件，不能直接套用旧 HTTP read timeout。 |
| 总 deadline | 约束整个请求的总时间，沿用既有业务期限；新增首结果或总时限须独立配置并验证正常长等待。 |
| activation keepalive | 只延长 serverless 实例活动租约，不刷新业务进度或请求总时限。 |
| 清理预算 | 独立限制取消发送、资源关闭和输出排空，超时后由连接管理与进程监管接管。 |

`MAX_INVOCATION_TIMEOUT` 默认 250 秒。stdio/TCP 反向调用按该请求连续等不到回包的秒数计时；反向 HTTP 将同一值分别用于 connect、read、write、pool，空行有字节到达即可延续 read 等待。
`MAX_REQUEST_TIMEOUT` 当前仅用于 serverless，并按最后一次输出计空闲；不得自动变为 stdio/TCP 的总 deadline。
原配 daemon 0.6.14/0.6.15 对反向 LLM 和 structured output 另有毫秒级 total、first response 和 idle 预算，0 代表继承，默认总时限通常为 240 秒。
首响应按解码出的第一帧计时，空 delta 也可构成一帧；收到第一帧后才启用该层读空闲。0.6.10 没有这三个专用配置，沿用其原行为。
把 SDK 的等待、daemon 到 Dify 的反向请求和最外层期限分开注入延迟，记录先到期的一层；单次非流调用也要覆盖这种等待。[daemon 的定义与配置](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.15/docs/backwards-llm-timeouts.md)
空行不计为业务进度，因此业务空闲或首结果 deadline 必须另行校准，不能因迁移自动启用同值限制。
验收包含 read idle 为 60 秒、每 25 秒有空行、首结果在 90 秒到达且外层期限允许的成功调用；可以按比例缩时验证，并以无心跳触发 read timeout 作对照。
容量、帧限制和超时的最终值在同一硬件与负载基线下确定，覆盖正常并发、合法长流、慢供应商和慢消费者。

## 7. HTTP 迁移合同

兼容基线按 SDK 0.11.1 的锁和实际调用点建立。
模型兼容层和上传对照 Requests 2.34.2，参数 File 下载及反向 HTTP 对照 HTTPX 0.28.1。[发行依赖锁](https://github.com/langgenius/dify-plugin-sdks/blob/v0.11.1/uv.lock)
历史同步探索锁定 HTTPX2/HTTPCore2 2.16.0，11 月异步候选锁定 2.16.2，12 月 2 日候选锁定 2.17.0，12 月 3 日正向动作候选将 HTTPX2 下限和锁定版本都提高到 2.17.1。
12 月 5 日的异步候选使用正式版 2.18.0，包含 2.17.0 的流式响应关闭重试修复，握手阶段的资源回收见 §12.1。[异步包依赖锁](../packages/dify-plugin-async/uv.lock)
File 下载对显式配置的 NO_PROXY 网段采用当前 HTTPX2 的匹配结果，版本差异和验证见 §11.5。

| 边界 | 实现与验收要求 |
| --- | --- |
| 证书与 TLS | 按请求来源保留 CA 环境变量优先级、证书文件/目录、默认信任来源、hostname/SNI；目标与 HTTPS 代理分别验证信任，覆盖 `REQUESTS_CA_BUNDLE` 与 `SSL_CERT_FILE` 同时存在及错误证书/主机名拒绝。 |
| NETRC 与认证 | 保留默认文件发现、显式配置、空密码、重定向后的凭据选择及非 ASCII Basic 编码；原 HTTPX 路径不额外发送 NETRC 凭据。 |
| 代理与 DNS | 覆盖直连、HTTP/HTTPS proxy、SOCKS4/4a/5/5h，以及 NO_PROXY 的域名、前导点和 CIDR；按原路径保持代理目标和解析位置。 |
| 请求准备 | 保留签名 URL、query、正文语义、multipart 字段、文件名、MIME 和上传源当前位置；差异按真实接收端是否接受判断。 |
| 请求头与诊断 | 保留合法字符与必要的尾部空白处理，拒绝 CR/LF 等非法输入；异常和日志只提供安全的字段名及失败阶段，凭据、代理密码与敏感 URL 脱敏。 |
| 重定向 | 保留各路径的开关、上限、方法/body/实体头变化和目标认证，跨 origin 凭据保持安全边界。 |
| 响应 | 保留有效 charset、JSON、SSE、音频和错误映射，按业务事件、文件 bytes 与结果验证，覆盖声明非 UTF-8 编码的有效响应。 |
| 上传下载 | 覆盖空文件、二进制、特殊文件名、非零文件位置、201 上传结果、下载校验、失败重试及完整成功后缓存。 |

使用原生客户端和响应对象，在实际调用处保留必要策略与转换，共享网络 backend。
共享 backend 不合并原 Requests 与 HTTPX 的认证、CA 和代理默认值；当前同步 HTTPX2 候选的统一策略不能直接作为兼容基线。
request hook 改为异步入口，复用纯校验逻辑；清点并替换依赖私有接口的代理和 stream 处理。
在 HTTPX2 2.17.1 中，`AsyncHTTPTransport` 的构造函数没有 `network_backend` 参数。普通路径先用原生 transport；确需自定义 DNS 或 SOCKS 行为的路径，在公开的 `AsyncBaseTransport.handle_async_request` 中使用 `httpcore2.AsyncConnectionPool(network_backend=...)`，并验证流关闭和异常映射。[HTTPX2 transport](https://github.com/pydantic/httpx2/blob/v2.17.0/src/httpx2/httpx2/_transports/default.py) · [HTTPCore2 池接口](https://github.com/pydantic/httpx2/blob/v2.17.0/src/httpcore2/httpcore2/_async/connection_pool.py)
初次迁移保持客户端的既有调用范围，拥有者的 `async with` 覆盖完整响应消费。
跨请求共享固定用途客户端时必须隔离 cookies、headers、凭据和代理状态，并在同一循环中创建和关闭。

HTTPX2 2.17.0 的 `files=` 接收可 seek 文件时仍会回到开头，异步迭代 multipart 时在事件循环线程调用同步 `read()`。
已是 bytes 的 File 上传直接传 bytes。对 STT 文件保留调用方当前位置，在既定大小预算内由有界执行器读取剩余内容再交给 `AsyncClient`；大文件若不能缓冲，须验证分段读取的发送路径及取消清理。
验收以接收端的文件字节和读文件的线程为准。[HTTPX2 multipart 实现](https://github.com/pydantic/httpx2/blob/v2.17.0/src/httpx2/httpx2/_multipart.py)

SDK 使用原生客户端和响应的公开关闭接口；自行实现的连接建立、SOCKS 握手等操作在失败或取消时，关闭尚由自己持有的 stream，并原样传播异常。
HTTPX2/HTTPCore2 内部的 TLS 清理和连接池状态问题由上游修复，SDK 不为这些缺陷增加补偿性的连接或池包装、私有状态修改或 monkey patch。
以发布前上游完成修复为依赖假设，跟踪 [CONNECT 后 TLS 失败的连接回收 #1226](https://github.com/pydantic/httpx2/pull/1226) 和 [AnyIO TLS 取消清理 #1335](https://github.com/pydantic/httpx2/pull/1335)。
发布候选冻结时复核修复的合并、发布及实际行为，据此选择依赖版本；尚未解决的问题记录为上游依赖风险，不转为 SDK 自行兜底的开发项。
验收保留异常强引用，覆盖单次与重复取消、AnyIO CancelScope、直连 TLS、代理后的第二次 TLS、上传 body 和消费间隙，观察对端关闭及单连接池后续调用成功。

## 8. 协议、serverless 与停止边界

### 8.1 基础协议和能力确认

基础输入保持 `request/backwards_response`，session 输出保持 `stream/error/end/invoke`，沿用现有注册和业务 payload。
local stdio 保留启动声明与 heartbeat 就绪，TCP 保留握手、声明和注册完成顺序，serverless 保留 HTTP 通路。
能力缺失时使用原有调用与终止政策，基础业务不等待新增 ACK，也不向旧端发送未知控制消息。

若交付取消增强，分别定义 daemon→SDK 的 session cancel 与 SDK→daemon 的单条 backward cancel。
两方向能力由双方分别确认，绑定实际进程、连接代次或部署实例，重连、替换和滚动升级后重新确认。
增强实施前为各 transport 固定承载位置、缺省行为和旧端容忍验证；发行包与版本只用于安装配对，不能代替对端能力确认。
追加可选字段的容忍不等于接受未知事件；只在逐版本验证过的既有信封或 HTTP 头中协商，不用未知 `cancel` 事件试探旧端。
serverless 的正向节点与反向 transaction 接收节点分别确认能力，取消作用于实际执行子调用的节点。

旧端和未协商连接禁用新增控制消息，基础业务照常运行。
SDK 在自己观察到结束、错误、超时、断连或本地取消后回收所属任务与资源；不能承诺收到对端尚未发送的停止信号。

### 8.2 保留产品 stop 行为

Chat/Completion 的现有 stop 通路写入停止标记，执行者可能在等待读取下一条模型记录时才观察该标记。
1.20.0 的 `AppTaskControlService.stop_task` 经 queue manager 设置标记，`AppRunner` 在取得下一条 `invoke_result` 后才调用 `publish`。因此，验收要分别记录 stop 响应和模型流实际关闭的时间。[任务控制](https://github.com/langgenius/dify/blob/1.20.0/api/services/app_task_service.py) · [消费模型结果的循环](https://github.com/langgenius/dify/blob/1.20.0/api/core/app/apps/base_app_runner.py)
Workflow/Agent 还受各自引擎和子调用的停止机制约束，前端收到停止事件不能证明模型连接已关闭。
本次保留这些入口的既有行为；不将“静默供应商期间调用产品 stop 后必须立即关闭连接”作为异步 SDK 的交付承诺。

验收分清可观察的边界：

1. 经正常产品入口启动旧、新测试插件，调用现有 stop API，对照记录前端停止、执行者结束和连接关闭，保证新包没有相对旧包的停止回归。
2. 单独在 SDK 边界触发任务取消、超时或 transport 断连，验证本地等待项、供应商响应、连接与子流在清理预算内回收，健康请求继续执行。
3. 若交付 daemon 取消增强，在实际支持该能力的连接上触发已到达 daemon 的请求取消，验证 session 和对应 backward 子 context 的回收；不能把该测试称为完整产品 stop 已打通。

关闭 SDK 或 daemon 持有的连接是本次可控边界。
Dify 内部反向业务、其后续插件调用以及供应商云端计算是否立即终止，取决于既有实现；本次不承诺跨服务的强制停止或已发生写入的回滚。

### 8.3 daemon 取消增强的时序与隔离

本节只约束实际交付并已协商的增强，不能作为原配旧 daemon 的先决条件。
在撤销 session→实例映射前保留实际进程或连接引用，使用独立、有时限且仍有效的控制发送上下文。
每条 backward 调用派生独立可取消 context，按 `(session_id, backwards_request_id)` 登记，使用 `WithContext` 副本传递给实际操作。
单条取消只结束对应子调用；session 正常结束、取消或连接失效时，按已协商的生命周期合同回收其剩余操作。
覆盖未知 ID、重复取消、结束与取消竞争、晚到回包，以及慢 session 清理期间健康请求继续完成。

反向 HTTP 将每条 transaction 的 request context 绑定到实际接收节点的子调用，关闭该流后须观察 daemon 子 context、出站 HTTP 和本地等待结束。
该绑定不能自动终止 Dify 内部尚在执行的业务；存储等无可取消底层接口的操作须按真实工作结束回收，不能仅移除登记后声称操作已终止。
旧运行时、后台任务和轮询保留既有生命周期政策；外部 Endpoint 浏览器断开后继续执行的政策单独保留并验收。

### 8.4 ASGI 与 Endpoint

ASGI adapter 保留 `/health`、`/invoke`、方法、正常状态、头部、Content-Type 和 JSON envelope。
生命周期回调创建的共享客户端放在应用对象或 ASGI lifespan state，Session 的 ContextVar 在每个请求任务内设置。Uvicorn 在不同任务中执行 lifespan 和请求，用 startup 中的 ContextVar 传递客户端会读到默认值。[ASGI lifespan state](https://asgi.readthedocs.io/en/stable/specs/lifespan.html#lifespan-state)
serverless 正文继续使用 JSON 记录加空行，保留反向调用独立 HTTP transaction 的路径；不能添加 SSE `data:` 前缀或把反向调用移入正向响应流。
先读完并校验请求 body，再由唯一监听者消费 `http.disconnect`，输出 await send 或经有界队列交给唯一 writer。
同时处理 send 失败与断连通知，加入明确调度让出点，验证首包、背压、异常隔离和有限关停。
替换 WSGI 启动与失效的 worker/threads 实现时，明确现有部署配置的映射及启动兼容性。
不把当前并未生效的 `SERVERLESS_WORKERS` 数值直接变成 Uvicorn 多进程数量；按实际部署和容量合同确定配置。

Endpoint 的内层 HTTP 请求仍由已缓冲的 hex bytes 解析，Werkzeug 继续用于相关解析、路由和响应信息。
Endpoint 保持 status/headers 加 hex body 的帧结构；Trigger 保持完整 HTTP 响应 hex 与重复 Set-Cookie；OAuth 保持凭据结果。
三类序列化分别验收，保留各自能表达的头部、状态、字符与二进制内容，并关闭 body、响应和文件。
Endpoint 的 headers map 维持原有限制，Trigger 的完整 HTTP 表达保留重复头；解析得到的 Request 及 multipart 文件也由请求作用域关闭。
Werkzeug `Response.close()` 不会替调用者关闭异步 body；Trigger 的业务 `EventIgnoreError` 也不等同于 asyncio 取消。

## 9. 安装配对与回退

### 9.1 发行隔离

异步 SDK 独立发行，旧 `dify-plugin` 分发继续保持同步接口合同。
`await`、异步流以及破坏旧 override 的 HTTPX2 响应/签名变更均进入新发行线，不让历史浮动依赖自动解析到这些接口。
只给新版 daemon 添加版本上界无法保护未升级的旧 daemon，不能作为发布隔离的替代方案。
分发名决定依赖解析，导入名决定 Python 模块，两者均隔离，避免不同发行包覆盖相同模块文件；这一区别见 [Python Packaging 指南](https://packaging.python.org/en/latest/discussions/distribution-package-vs-import-package/)。

新插件显式依赖新分发并使用新导入名，最终包的直接及间接依赖图不引入旧同步 SDK，避免导入时再次触发 gevent patch。
同步源码、历史锁和旧包保持原配关系；迁移保留插件 author/name，版本和校验和随重打包变化，各包使用独立工作目录与 Python 进程。
插件 manifest 的顶层 `version` 原样保留 daemon 接受的后缀，如 `0.3.7-fix1`。该字段沿用 SDK 0.11.1 的校验；Python 分发的版本约束和 `minimum_dify_version` 分别按自身规则处理。[manifest 校验与样例](https://github.com/langgenius/dify-plugin-sdks/commit/307c4d60db9ead0e554dcb866445f7973ccfdf65)
新包继续以 manifest 中的入口运行，原配 daemon 的预热失败或找不到旧 SDK 补丁目标不得成为启动失败；在最终包上验证这一点。
配套 daemon 可按分发元数据识别和预热新 SDK，不能要求所有旧部署先具备该识别逻辑。

### 9.2 包内材料与安装入口

新包使用明确的版本范围并附精确解析结果，同步更新 `pyproject.toml`、`uv.lock`、`requirements.txt`、入口和全部分类模板。
记录并使用各原配镜像内的 Python、uv 版本及可读取的锁格式；宿主机最新 uv 的解析成功不能替代旧镜像安装验收。
打包器对已有 requirements 和 frozen lock 的复用不代表它们与当前声明一致。
材料一致性必须在新包发布前验证，让未经修改的旧 daemon 也取得可运行的完整包；新版 daemon 的检查只是额外保护。
锁和 constraints 的作用范围以安装命令为准，参见 [uv 锁定与约束说明](https://docs.astral.sh/uv/pip/compile/)。
daemon 在存在 `pyproject.toml` 但缺锁时按镜像配置选择不同依赖输入的历史问题，单独跟踪 [#860](https://github.com/langgenius/dify-plugin-daemon/issues/860)，由 WH-2099 后续处理。
该选择规则的修复不纳入本次异步迁移的范围或发布前置条件。

| 安装边界 | 必须落实的行为 |
| --- | --- |
| 有效环境 | 发布验收读取实际分发名和版本核验配对；如改动安装器，在有效环境和冷安装两条入口使用同一检查。 |
| 精确依赖结果 | 新包携带一致的有效锁和由同一锁导出的 requirements；仅有 requirements、没有 pyproject 的包按既有 requirements 路径验收。 |
| 重新解析 | 缺锁、忽略锁、额外 `--upgrade` 和分支变化后，旧分发仍解析到同步接口，新分发只装异步接口；独立发行保证两者不会因版本号越界混用。 |
| 材料冲突 | 最终包内声明、锁、requirements 与实际分发必须一致；新异步声明配旧 frozen 锁或旧 requirements 在发布前失败。配套安装器如有配对校验，也要拒绝该组合。 |
| 多种安装路径 | 默认、镜像、serverless 构建及系统提供的开发安装入口采用同一配对规则，独立核验各分支实际结果。 |
| serverless | 使用目标部署的真实构建器完成 `.difypkg → Python 镜像`，核对启动入口、依赖与不可变镜像身份。 |
| 回退 | 恢复插件包、SDK、依赖结果与运行镜像的完整匹配组合，并验证调用。 |

版本核验读取安装元数据，分发名按标准归一化、范围按完整版本约束判断；不以导入 SDK 或从字符串提取一个版本号代替。
打包与安装分别覆盖 `--frozen` 的材料陈旧风险、忽略锁后重新解析，以及安装工具不接受 `--frozen` 与 `--upgrade` 同时使用的配置分支。
remote/debug 继续接纳旧注册，其自行启动环境由开发者管理。
独立发行能隔离本次运行时变化，其他依赖的跨版本变化仍按冻结包和安装结果验收，不能由发行名推导出整个依赖图兼容。

## 10. 实施顺序与验收

| 阶段 | 交付内容 | 通过条件 |
| --- | --- | --- |
| A 固定基线 | 从 0.11.1 的模型、manifest、中断和文件断言开始。用同步 fixture 对照 §3.2 的旧端单帧与新版重组，固定分发名、镜像、平台、stop 行为及性能基线。 | 用 1.17.1 和 1.20.0 取得文件并校验字节和元信息。独立 wheel 能构建、安装、运行。记录各预算的测量方法和通过值。 |
| B1 打通 stdio | 最小异步 wheel 和 Tool 经真实入口完成注册。Tool 通过 Session 发起反向 storage 调用，结果经唯一 writer 返回。 | 原配 daemon 收到声明和 heartbeat，两个并发请求正确接收交错的反向回包，各有唯一的 end。在 SDK 本地取消其中一个请求后，另一个能完成，等待项归零。 |
| B2 迁移接口与 HTTP | 在同一条执行链上接入其余 hook、文件、HTTPX2 和插件模板。先做 LLM 流/非流与在线网盘，再逐类补齐 §5。 | 正反向结果与发布版对照，§3.2 和 §7 的业务断言通过，零次迭代、首块退出和取消均回收资源。 |
| B3 接入 TCP 和 serverless | 复用请求调度和序列化，分别实现 TCP 握手重连、ASGI 请求/响应及反向 HTTP transaction。 | 逐帧对照握手和响应。慢请求不阻塞健康请求，断连和关停能回收资源，三个 transport 均可关闭增强能力直接调用。 |
| C：最终包与双向安装 | 固定原样旧同步测试包和新异步测试包，逐项执行 §3.1；覆盖默认、镜像和目标 serverless 构建。 | 原配旧 daemon 安装新包、新部署安装原样旧包、正反向及旧→新/新→旧交叉调用、原有 stop 回归、冷安装/重建/回退通过。 |
| D：发布验证 | 执行代表性持续负载和平台测试，完成迁移文档、模板、版本说明及部署顺序。 | 基础功能和各自资源合同满足要求，正常负载无回归，首包、尾延迟、吞吐达到阶段 A 门槛，完整组合可回退。 |
| 独立增强 · daemon 控制与分发 | 可单独交付两方向能力确认、取消、反向 context 绑定和有界分发，限定在 SDK/daemon 内。 | 每项只对实际支持的组合声明。关闭增强后仍通过 B1 至 C 的验收。 |

SDK 改动覆盖导入空间和构建入口、`__init__` 导出、`plugin.py`、`core/runtime.py`、executor/router、Session 上下文、`interfaces/`、`protocol/`、`invocations/`、`file/`、HTTP 工厂与 backend、三个 server、配置、schema 文档、测试 fixtures、`tests/__main__.py`、CI、coverage 配置及依赖锁。
一并核对文档生成器的模块名单、`python -m` 文档入口、wheel 元数据、发布 workflow 和 PyPI 项目绑定；Python 包名迁移不改插件 CLI 二进制名或 manifest 的 `python` 语言值。
现有发布 workflow 匹配 `v*`，对照仓库根项目版本、验证提交可从 `origin/main` 到达，发布目标指向 `dify-plugin`。
11 月 21 日查询 PyPI 和 TestPyPI 的项目 JSON，`dify-plugin-async` 均返回 404。名称可注册性与发布权限仍需确认。
阶段 A 为异步分发固定独立的标签匹配规则、构建目录和 PyPI Trusted Publisher，分别检查两份 wheel 的 `Name`、导入路径及发布目标。[现行发布流程](https://github.com/langgenius/dify-plugin-sdks/blob/v0.11.1/.github/workflows/release.yml)
从异步发行线删除 `_gevent`、运行时的 gevent/greenlet 依赖和相关导入副作用，同步更新 daemon 的新插件模板、生成的 Python 最低版本和接口示例。
新进程验证导入 SDK 不替换 socket/threading，也不创建后台执行任务。
异步测试复用 AnyIO pytest 支持并固定 asyncio backend，保留真实子进程、pipe 和 socket 验证。
开发用 `PluginRunner` 的同步 CLI 控制接口单独验证移除 gevent 后的真实线程、子进程和关闭行为，避免把它的阻塞调用带入插件事件循环。

每个 SDK 代码阶段运行 `just check` 和 `just test`，组合候选执行 `just coverage` 与 `just build`，覆盖 Python 3.12/3.13。
开发文档说明所有必要的 await、异步流关闭、File 读取及元数据 helper 变化，确保示例可运行。

### 必须覆盖的组合

| 维度 | 验收组合 |
| --- | --- |
| 正常功能 | 在对应产品支持范围内验证 LLM 流/非流、structured output、usage/tool calls、多模态、轮询、完整 embedding 批次、TTS、Tool 分块与结束块、Agent 与在线文档单帧、网盘的两种格式及产品文件结果、分页、Endpoint、Trigger 与 OAuth。 |
| 产品与 daemon | §3.1 每一原配组合；新包在旧 daemon 上关闭所有增强能力后仍通过；配套 daemon 候选在旧产品上运行时不修改主产品。 |
| 运行时共存 | 同一租户用不同插件 ID 的旧包和新包并发，测试两个方向的反向调用。同一 author/name 的版本另外走升级、再次调用和回退，核对凭据、工作目录与实际载入的 SDK。租户安装记录按 `(tenant_id, plugin_id)` 唯一。[安装记录模型](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.15/internal/types/models/installation.go) |
| 控制能力 | 基础版验证能力缺失和旧端；若交付增强，再验证两方向分别启用/关闭、重连、进程替换、混合版本和多 daemon 节点。 |
| 用户停止 | 对照各版本原有 stop 行为；从 SDK/daemon 实际收到的取消或断连验证清理预算和健康请求，并保留 Endpoint 断连政策。 |
| 安装重建 | 有效环境、有效旧锁、缺锁、`PLUGIN_IGNORE_UV_LOCK` 加 `PIP_EXTRA_ARGS=--upgrade`、仅精确 requirements、最终包材料冲突、旧新分发/间接依赖、默认/镜像分支及 serverless 重建。 |
| 关闭与竞争 | 零次迭代、提前 break、首块预读、DNS/TCP/TLS/SOCKS、上传、消费间隙、序列化或写出失败、重复取消、超时与关停同时到达；后续请求可用。 |
| 容量与计时 | 合法大帧、正常排队、阶梯并发、慢供应商、慢消费者、整条通道停读、空行心跳与延迟首结果、持续有进展的长流。 |
| 平台与部署 | 在承诺支持的平台上实测 pipe、signal、TLS、安装和关停；serverless 使用目标构建器与实际启动配置。 |

所有集成验收使用真实 SDK、transport 和最终格式的测试包，供应商响应可来自受控服务。
旧同步样本至少包含锁定 0.10.2、0.11.0 和 0.11.1 的原样包，固定源码、wheel、锁、镜像摘要和基础请求。0.11.1 的真实样本可取官方 Google Drive 0.1.19，它的锁约束 SDK，manifest 声明的最低 Dify 版本为 1.9.0；该声明本身无法预测网盘大文件在 Pipeline 中的结果。[官方插件声明和锁](https://github.com/langgenius/dify-official-plugins/tree/009711fe4a3636427dec77f8b912127a73abafbe/datasources/google_drive)
执行边界固定为生产使用的 Linux 容器及已确认支持的平台；其他平台或未取得的 serverless builder 不由本地 PoC 推定通过。
持续负载在相同 CPU、内存、供应商延迟、输出量和并发下对照 0.11.1 与异步候选。分别运行短标量调用、长流、嵌套反向调用和慢消费者；记录成功率、吞吐、首块及完成延迟 p50/p95/p99、循环延迟、RSS、FD、任务、线程与队列字节。停止施压后再检查资源是否回落，性能阈值在测量候选前冻结。
发布记录只声明实际通过的功能、平台、取消入口和部署组合；完整异步实现、真实混跑、serverless 构建及负载验收完成前保持待实施或待验收状态。

## 11. 重要调研过程与证据

过程记录只保留影响最终方案的调查和验证，不保留逐轮工作日志或历史方案正文。

| 时间 | 调研与验证 | 对方案的影响 |
| --- | --- | --- |
| 2026-10-12—10-13 | 从两套 HTTP 直接依赖出发，检查上下游调用与现有测试，多轮交叉复核测试质量和兼容行为。 | 确定先建立有效的业务合同与边界测试，再推进底层客户端和运行时重构。 |
| 2026-11-02 | 完成同步 HTTPX2 候选的调用链检查、客户端差分及多角度审查，清点 gevent 的导入副作用与直接调用。 | 区分插件 Python 接口升级与产品正常使用兼容，将 HTTPX2 和移除 gevent 纳入原生异步方案。 |
| 2026-11-09—11-11 | 按负责人要求复核组件范围和双向兼容，检查发布依赖范围、旧 daemon 解析器、产品 stop、安装器和真实插件。 | 采用独立发行，限制 Dify 核心改动范围，明确旧端能力与停止政策。 |
| 2026-11-11 | 11 个专项审查覆盖函数与消费者，随后独立复核；另以 4 个不继承对话的审查任务检查最新方案，并执行安装、取消、pipe 等 PoC。 | 收敛为当前方案；最后一轮重点补充 TLS 失败后的池容量回收和 requirements 的实际适用范围。 |
| 2026-11-17 | 检查上游 PR、2.16.2 wheel 与当时主分支；使用本地 wheel 验证 6 个依赖安装场景。 | 确认 TLS 缺陷仍存在，且 requirements 的精确版本只在读取它的安装路径生效。 |
| 2026-11-17—11-20 | 负责人明确上游缺陷不由 SDK 兜底；daemon 历史安装差异建 #860 并延期；再次检查上游状态。 | 将两项处理决定写入方案，汇总为本文件。 |
| 2026-11-21 | 对照发布版 SDK 0.11.1、Dify 1.20.0、三个 daemon 安装器和最新官方插件，回放网盘文件并验证 HTTP 与 ASGI。 | 更换实现起点，补入产品端的文件断言，先在 stdio 上打通调用再扩展；实验见 §11.3。 |
| 2026-11-27 | 对照正式 wheel、原配 daemon、官方插件和公开 Dify 工作流，实测跨插件、跨租户、升级回退和 TLS。 | 修正启动、模型、Tool 和错误协议；明确旧 Pipeline 的故障与上游 TLS 发布门槛，见 §11.6。 |
| 2026-12-02 | 比较三个 HTTPX2 版本，复查四个发布边界，在 0.6.16 上运行安装器并通过产品调用 LongCat。 | 确认响应关闭可重试，记录 HTTPX2 的 Cookie 目录长度限制，修复实际请求、模型计费、Tool 和会话顺序，见 §11.7。 |
| 2026-12-03 | 核对 PyPI 并提高异步包全部直接依赖的下限，刷新锁文件。 | 校验 wheel 和源码包的依赖声明，复跑 daemon 安装和发布检查，见 §11.8。 |
| 2026-12-05 | 复验 JSON/XML 流、并发转录、阻塞清理和最新 HTTP 依赖。 | 修复角色帧后的围栏识别，按活动输入字节限制并发，为 Werkzeug 响应增加工作线程清理接口，见 §11.11。 |
| 2026-12-07 | 在四版 daemon 上完成工具流、Endpoint 分帧与候选 wheel 复验，并接入异步覆盖率门禁。 | 明确工具流键冲突报错与帧长预算，接入 90% 行 / 80% 分支异步覆盖率检查，见 §11.12。 |
| 2026-12-11 | 完成多轮独立审查与并发、安全、算法及精简加固，异步测试扩至 362 项（96.95% 行 / 93.49% 分支）。 | 拆出 `tool_calls.py`、折叠 `http_content.py`、修复取消传递与多处 DoS/HTTP/适配器边界；旧 wheel 哈希已过期，发包前需重建并复跑 daemon/forward 对照。 |
| 2026-12-14 | 完成三轮实现、独立复审与复验，覆盖 Python 3.12、3.13 和发布版 0.11.1。 | 复验 daemon 0.6.17、Dify 1.20.0 的工作流和 Pipeline，以及 Dify 1.21.0 的请求与消息解析，见 §11.13。 |

审查结合逐函数阅读、调用点检索、既有测试和临时 PoC；静态函数库存不等于所有函数分支都已动态验证。
新旧 Tool 的真实混跑已在 1.20.0 完成，完整接口、其余传输和生产负载仍以第 10 节为验收目标。

### 11.1 源码依据与审查覆盖

11 月 21 日获取远端 refs 后，SDK 的 `origin/main` 和最新发布标签 `v0.11.1` 同指 `8b1ed457`；工作分支 `6257aab8` 与它从 `8971c603` 分叉。
发布版使用 Requests、HTTPX 和 gevent。同步 HTTPX2 分支记录了客户端迁移的行为差异。旧插件样本另保留 0.10.2 和 0.11.0。[SDK 正式版](https://github.com/langgenius/dify-plugin-sdks/releases/tag/v0.11.1) · [两个分支的差异](https://github.com/langgenius/dify-plugin-sdks/compare/6257aab8...8b1ed457)
仓库中早期的 `chore/remove-gevent-runtime` 使用 `ThreadPoolExecutor.submit` 执行请求。新实现以 asyncio task 调度每个请求，导入副作用用隔离解释器重新验证。[早期分支的 IOServer](https://github.com/langgenius/dify-plugin-sdks/blob/0b017945/src/dify_plugin/core/server/io_server.py)

本轮核对的主分支为 Dify `47527178`、daemon `1fa10988`、官方插件 `009711fe`、HTTPX2 `0022c4b4`。产品行为按 §3.1 的 release 检查；daemon 取 0.6.10（`1310a18b`）、0.6.14（`c0d79c6f`）、0.6.15（`14d71482`）。此前调查的 Dify `d2df02be`、官方插件 `60804e30` 仅用于回看当时的结果。[Dify](https://github.com/langgenius/dify/tree/47527178f97b7a4b8950506fec4589bb6a53e017) · [daemon](https://github.com/langgenius/dify-plugin-daemon/tree/1fa10988ce3fb69af48538d3a6d405fcd4769afc) · [官方插件](https://github.com/langgenius/dify-official-plugins/tree/009711fe4a3636427dec77f8b912127a73abafbe) · [HTTPX2](https://github.com/pydantic/httpx2/tree/0022c4b4bf1f0af848b287d86df012b2e8e2c935)

下表汇总各专项已经追踪的边界，实施仍需为新签名和最终包补齐对应测试。
这些 commit 是调研证据快照，实施时须重新固定目标发布基线。

| 专项 | 核对的函数与调用边界 | 已落入计划的约束 |
| --- | --- | --- |
| SDK 运行时 | `Plugin` 初始化/注册/执行，`Router.dispatch`，`IOServer`，`Session`，stdio/TCP reader/writer，ContextVar 与配置。 | 构造和运行分离、唯一 writer、原帧上限、请求隔离、原任务关闭、逐 transport 超时。 |
| 模型 | `AIModel` 元数据链、各模型 `invoke/_invoke`、LLM wrapper/轮询、`ModelFactory`，16 个 executor 模型入口。 | 流/非流业务模式、完整结果、动态 helper 的 await 传播、共享 schema 隔离。 |
| 反向调用与文件 | `BackwardsInvocation` 两个 transport，全部 `invocations/`，`File.blob` 与上传两阶段。 | 先登记再发送、ID 与字段不变、完整聚合或首条返回后的显式关闭、完整下载缓存、旧端本地清理边界。 |
| 扩展接口 | Tool/Agent 的 `invoke`、provider 凭据、Datasource 分页/内容、OAuth 与 dynamic select 的 hook/Protocol/consumer。 | 按具体 action 和产品版本处理 blob，默认凭据结果、OAuth 及旧 action 保留。 |
| Endpoint/Trigger/serverless | handler、executor、`deserialize_request/serialize_response`、serverless reader/writer、`SetupFunction`。 | 原 JSON/hex、响应与请求分别关闭、ASGI 断连单一监听者、真实 builder 验收。 |
| HTTP | `client/headers`、transport/backend、OAI 兼容层、文件及反向 HTTP 请求与流。 | 按来源保留 CA/认证/代理、合法心跳长等、SDK 自有资源关闭，以及上游 TLS 清理和连接池修复的版本验证。 |
| 线协议 | `ParsePluginUniversalEvent`、各注册 handler、`GenericInvokePlugin/invokePluginOnce`、transaction writer、Dify `BasePluginClient`。 | 注册与正常报文不变、未知控制事件不探测、双方确认与原配旧端验证。 |
| daemon 生命周期 | `StartStdout/Listen/WriteContext`、session 绑定、`InvokeDify/WithContext`、transaction handler、stream/listener 关闭。 | 限定局部改动、单个 backward 隔离、可控资源边界、Endpoint 原断连政策。 |
| 安装 | `InitPythonEnvironment`、依赖文件选择、pip/sync、预热、历史 SDK patch、进程启动及 serverless 委托。 | 独立发行、原配旧端可启动、材料检查前移、镜像/重建/回退分支独立验收。 |
| 真实插件与打包 | 官方插件声明与锁、OpenAI、Google、CoT Agent、Notion、GitHub Trigger、Slack Endpoint 的调用边界；模板和 `Packager.Pack/generatedFiles/exportRequirementsFromUv`。 | 插件内部完整调用链迁移、最终包材料一致、原样旧包验收、无须批量迁移官方插件才能发 SDK。 |
| 产品边界 | 各 stop controller、`AppTaskService`、queue manager、runner、`BasePluginClient._stream_request` 及反向模型/app 调用。 | 保留原 stop 行为；不承诺未传递的静默取消、嵌套 Dify 业务硬停止或云端计算终止。 |
| 主审补核 | 顶层导出、`cli.main/generate_docs`、文档模块名单、`IntegrationConfig`、`PluginRunner` 及构建/发布 workflow。 | 分发和导入迁移完整，CLI 进程合同保留，测试与发布不能继续隐式依赖旧 namespace 或 gevent。 |

### 11.2 历史快照的验证结果

| 验证 | 结果及证明范围 |
| --- | --- |
| 官方插件依赖清点 | 在 `60804e30` 的 273 个包中，249 个 SDK 声明允许 `0.12.0`。11 月 21 日重新计算了两个快照，现值见 §11.3。 |
| 离线 wheel 与真实 uv 解析 | 9 个场景复现同名异步版本破坏旧同步调用、上界保护的局限、独立发行可共存、旧锁/requirements 错配及原入口启动；wheel 只模拟接口，不是完整异步 SDK。 |
| 真实 packager | 对官方 Google 插件执行 `Packager.Pack()`，成功生成 `.difypkg` 并导出精确 `dify-plugin==0.10.2`；证明现有包格式可复用。 |
| 旧端解析器 | daemon 0.6.10/0.6.14 接受既有信封的附加字段；未知 session type 会失败；SDK 的未知 cancel 事件触发解析错误。 |
| 产品停止 | 使用三个支持版本和 main 的原函数、模拟 Redis/事件对象及真实 HTTP 流，观察到 stop 标记设置后静默读取仍等待，下一条记录到达才触发关闭。 |
| 资源与上下文 | PoC 验证异步生成器跨任务关闭的 ContextVar 错误、默认 64 KiB reader 限制、首结果后关闭及 Werkzeug 不自动关闭异步 body。 |
| HTTP 差分与取消 | 7 个差分用例确认 CA/NETRC 来源策略及心跳 read-idle；20 轮普通异步流取消后连接池可复用；HTTPX2/HTTPCore2 2.16.0 的 TLS 握手取消仍复现连接未及时关闭。 |
| TLS 上游版本复核 | 2026-11-17 使用官方 HTTPCore2 2.16.2 wheel 和当时主分支 `3d83a70d` 的受控 backend，复现 CONNECT 后 TLS 失败或取消仍留下 ACTIVE 连接、占用池容量并导致后续 PoolTimeout；这不是完整 TLS/HTTP/2 部署验证。 |
| requirements 的实际范围 | 本地 uv 0.13.8 与两个版本的测试 wheel 验证 6 个场景：读取精确 requirements 安装 1.0.0，有 pyproject 而缺锁的 sync 安装 1.1.0，有效锁保留 1.0.0；去掉 frozen 本身不强制升级，显式 upgrade 后才选到 1.1.0。 |
| daemon 共享流 | 3 个 Go PoC 在 race 检查下验证慢 session 阻塞、忽略满队列错误会丢块、关闭后已保留回调仍可执行；这些是现有函数边界，异步迁移不得加剧。 |

SDK 定向回归覆盖模型、运行时/路由、反向调用/文件、扩展接口、HTTP 和 serverless，均通过；不同专项有重叠，不将用例数相加当作独立覆盖总数。
反向 `multimodal_rerank` 在受检 SDK/daemon 有入口；复核到 Dify 1.20.0 的 inner API 仍只有通常的 rerank 路由。此组合继续列为产品能力缺口。[Dify inner API 路由](https://github.com/langgenius/dify/blob/1.20.0/api/controllers/inner_api/plugin/plugin.py)
临时 PoC、源码副本和逐函数工作清单在汇总后清理，本文保留决策、可定位的源码依据、验证边界和后续验收要求。
独立复核还补充了非流 LLM 必须读完整反向流、安装必须使用原配镜像工具版本两项精度要求，均已进入方案。
历史测试结果属于对应源码与依赖快照，实施阶段须将必要回归固化进正式测试，并由阶段 C/D 验证最终组合。

### 11.3 2026-11-21 的实测与复现

**在线网盘。** 在 Linux / CPython 3.12.13 下安装 PyPI 的 `dify_plugin-0.11.1-py3-none-any.whl`，核对 SHA-256 为 `8d838714aee57e96d84fc8326444d150bfceff8f8a3fa267da19c40f28c8ed8e`。
复用 `tests/fixtures/plugins/contract_plugin` 的 drive fixture，仅声明 drive，让 `_download_file` 返回重复的 `bytes(range(256))` 截至指定长度，并携带文件名和 MIME。
通过 stdin 发送 `invoke_online_drive_download_file`，读 stdout 至 session 的 `end` 并统计数据帧。
将同一 payload 交给四个 tag 的下载消息模型，执行 `DatasourceManager.stream_online_results` 和 `stream_node_events` 到 `outputs["file"]`。成功案例逐字节对照写入存储的内容，检查文件名、MIME 和长度；旧版接收分块的案例同时断言存储没有收到文件。
回放使用 SQLite 保存 ToolFile，内存字典接收对象存储写入，替换了插件查找、凭据查询及 daemon 网络输入。完整 Compose 留待阶段 C 验收。[发行 wheel](https://pypi.org/project/dify-plugin/0.11.1/#files) · [SDK 路由边界用例](https://github.com/langgenius/dify-plugin-sdks/blob/v0.11.1/tests/core/test_plugin_routes.py) · [产品 Pipeline 回归](https://github.com/langgenius/dify/blob/1.20.0/api/tests/unit_tests/core/datasource/test_datasource_manager.py)

| 发送方与原始字节 | stdout 数据帧（含文件结束块） | Dify 1.17.1 / 1.18.0 / 1.19.0 | Dify 1.20.0 |
| --- | --- | --- | --- |
| 0.11.1，3 MiB | 1 条 blob | 文件及写入内容一致 | 文件及写入内容一致 |
| 0.11.1，3 MiB + 1 字节 | 385 条数据块 + 1 条空结束块 | 节点 succeeded，`file=None` | 恢复 3,145,729 字节 |
| 0.11.1，7 MiB | 896 条数据块 + 1 条空结束块 | 节点 succeeded，`file=None` | 恢复 7,340,032 字节 |
| 同步 HTTPX2 分支，3 MiB + 1 字节 | 1 条 blob | 文件及写入内容一致 | 文件及写入内容一致 |

另将 7 MiB 样本的最后一条空块移除。1.20.0 的节点抛出 `ValueError`，对象存储写入次数为零。
上游的成对修订也要求先部署能重组分块的 API 和 Pipeline worker，再启用会发分块的插件；只升级 daemon 不能补齐这条产品路径。[SDK #419](https://github.com/langgenius/dify-plugin-sdks/pull/419) · [Dify #46126](https://github.com/langgenius/dify/pull/46126)

**安装、异步资源与回归。**

| 实验与输入 | 观测结果与适用范围 |
| --- | --- |
| 在 0.6.10、0.6.14、0.6.15 使用原函数 `ConstructPluginRuntime → InitPythonEnvironment → getInstanceCmd`。fixture 依赖本地 `dify-plugin-async==0.12.0` 测试 wheel，附 uv 0.13.9 生成的 revision 5 锁和对应 requirements。分别使用宿主 uv 和下表从原配镜像提取的 uv。 | 各 tag 的默认与镜像分支均从冷环境启动，并在复用环境后再次启动。最小 asyncio 入口在宿主 CPython 3.12.13 核对新分发版本，并断言环境中没有旧模块。旧补丁记录找不到 SDK 版本，启动成功。最终依赖图、原镜像内安装和注册仍由阶段 C 验收。 |
| 对 `009711fe` 中每个 `manifest.yaml` 的同目录 `pyproject.toml` 解析直接依赖，按 PEP 503 归一化名、PEP 440 判断 `0.12.0` 是否在范围内，再分别读取 `uv.lock`。 | 共 274 个插件，236 个声明接受同名 0.12.0，38 个排除。锁定 SDK 0.10.2、0.11.0、0.11.1 的包数分别为 269、4、1。这是仓库内样本，部署时还取决于实际安装入口。 |
| 在回环 TCP 上启动 Uvicorn 0.54.0 和 h11，HTTPX2 2.16.2 的单连接客户端对最小 ASGI 应用读首条后关闭，随后请求 `/health` 再读完整流。 | 应用收到 `http.disconnect`，健康检查为 200，第二次响应逐字节保留两条 JSON 记录及空行。lifespan state 可见，startup 的 ContextVar 在请求中取默认值。这次验证使用最小应用，目标构建器仍待验证。 |
| 同一服务接收 multipart。文件内容 `abcdef`，起始游标 2，以 Requests 2.34.2 和 HTTPX2 2.16.2 分别上传；用记录读取线程的文件对象检查执行位置。 | Requests 收到 `cdef`；HTTPX2 的 `AsyncClient.post(files=...)` 收到 `abcdef`，并在循环线程读取。将剩余内容在线程读取后作为 bytes 上传，接收端恢复 `cdef`。 |
| 用 HTTPX2 2.16.2 的 MockTransport 和可记录关闭次数的异步响应体，比对先开响应再返回生成器、首次迭代才开响应两种写法。 | 前者在零次迭代后关闭生成器，响应关闭次数仍为 0。后者零次迭代没有打开响应，读一块后离开 `aclosing`，响应关闭恰好一次。 |
| 本地同步 HTTPX2 分支执行 `just test -q`；正式版源码按下列命令执行相关回归。 | 分支 1,852 项通过，另有 8 个 subtest；0.11.1 指定范围 594 项通过，含安装 wheel 后通过真实 stdio 注册、并发和错误恢复。daemon 0.6.15 的三项反向调用测试通过，覆盖超时继承、两种 LLM 入口的流/非流及普通 Tool。 |

在 SDK `v0.11.1` 检出目录运行以下回归命令。

```bash
just test -q tests/core/test_plugin_routes.py tests/entities/plugin/test_declaration.py \
  tests/servers/test_io_server.py tests/interfaces/model/openai_compatible/test_http_llm.py \
  tests/interfaces/model/openai_compatible/test_http_embedding_rerank.py tests/integration/test_stdio_plugin.py
```

在 daemon `0.6.15` 检出目录运行反向超时测试。

```bash
go test ./internal/core/dify_invocation/calldify \
  -run '^TestBackwards(LLMTimeoutInheritance|LLMEndpointsUseNewBudgets|ToolRetainsLegacyTimeout)$' -count=1
```

**原配镜像。** 对三个标签执行 `skopeo inspect --raw`，按 `linux/amd64` 选出平台 manifest。核对安装 uv 的层摘要，提取 `/usr/local/bin/uv` 运行 `--version`，三者均能用 `sync --no-dev --frozen --offline` 安装上述 fixture 锁并启动入口。各镜像的 `python3.12/patchlevel.h` 均声明 3.12.3；本次在宿主执行了镜像中的 uv，整套镜像运行仍属于阶段 C。

| `docker.io/langgenius/dify-plugin-daemon` 标签 | 镜像中的 uv | linux/amd64 manifest 摘要 |
| --- | --- | --- |
| `0.6.10-local` | 0.12.2 | `sha256:0b8f1f1e766826352d868aaf8c9eeeee8e37a3a3b023044ed8ab0d145f853cdf` |
| `0.6.14-local` | 0.13.6 | `sha256:1fb555e231e318c9fb25f9eb67d301ecbb247e1e8835ba7b1827a23d405af448` |
| `0.6.15-local` | 0.13.7 | `sha256:fac7633fc087d1fc11fd2c788605e9104bea04f817f8200357801c37e81e18cf` |

### 11.4 2026-11-23 的实现与验收

`feat/native-async-runtime` 从重新获取的 `origin/main`（`8b1ed457`）建立。
独立分发使用自己的源码、依赖锁和构建入口。[异步 SDK 与示例](../packages/dify-plugin-async/README.md)

| 实现范围 | 本次取得的结果 |
| --- | --- |
| B1 源码目录启动 | 在 Linux、CPython 3.12.13、uv 0.13.9 上，三个 daemon 标签的默认和镜像安装器都从已展开的示例目录安装 wheel 并收到心跳。11 月 24 日复核发现，该入口跳过了归档清单校验。原混合示例在三个版本的正式校验中全部失败，完整安装结果见 §11.5。 |
| B1 会话与关停 | 两个 Tool 并行等待 storage，按请求 ID 逆序回包后各取回自己的值。复用会话 ID 后取消其中一个，得到一组 error/end，另一个正常结束。子进程与会话测试还覆盖超长行恢复、迟到回包、未消费队列释放，以及取消后仍在运行的阻塞工作占用原有名额。[stdio 测试](../packages/dify-plugin-async/tests/test_stdio.py) · [资源回收测试](../packages/dify-plugin-async/tests/test_lifecycle.py) |
| B2 首批模型与文件接口 | 回环 HTTP 服务验证了流式首块、并行非流响应、工具调用、思考内容、分次上报的用量、计费、提前截断和取消后的连接关闭。文件经过真实 HTTP 下载、签名 URL 反向调用和 multipart 上传，逐字节核对内容和 MIME。另验证了跨主机重定向不泄露凭据，以及文件与模型路径分别读取对应的 CA 配置。[HTTP 测试](../packages/dify-plugin-async/tests/test_http_calls.py) |
| B2 网盘 | 能力未知时，3 MiB 加 1 字节仍以单帧成功传输，7 MiB 在输出任何文件帧前显式失败。明确支持重组时，7 MiB 经 8 KiB 分块和空结束块还原，内容与元信息均通过断言。[网盘测试](../packages/dify-plugin-async/tests/test_drive.py) |

在 SDK 根目录执行以下命令。最后一条的参数是要验证的 daemon 版本的源码目录。

```bash
just check
just test
just build-async
just test-async-daemon /path/to/dify-plugin-daemon
```

daemon 验收通过真实 stdio 发送反向回包，存储结果由测试提供。
本轮测试使用宿主解释器和各标签的启动器，完整产品镜像、API/worker、跨插件混跑与吞吐仍由 C/D 验收。
旧 daemon 会记录未识别 SDK 版本的日志，随后完成启动。
本地取消通过 `Plugin.cancel(session_id)` 触发，产品 stop 的传递仍按 §8 验收。
现有同步 SDK 的 1,832 项测试通过，独立包的 18 项测试在 CPython 3.12.13 和 3.13.15 均通过。

B2 后续需要按 §5 补齐其他模型、Agent、Trigger、Endpoint、OAuth 等接口，并按 §7 检查代理和 TLS。
新包的业务 HTTP 使用 HTTPX2 2.16.2。tiktoken 间接依赖 Requests，离线估算缺失的 token 数时需要预置 GPT-2 词表。
B3 再接入 TCP 和 ASGI，C/D 验收完成后再定正式版本。

### 11.5 2026-11-24 的独立复核与修复决策

复核时本地分支的起点与远端 `main` 均为 `8b1ed457`。
用修复前保存的源码回放有效请求，并将返回值与发行 SDK、daemon 的 Go 类型或本地 HTTP 服务实际收到的数据对照。
每类问题由另一位审查者或独立入口复验，修复后沿同一条路径检查结果。

| 问题与成因 | 比较的修法 | 选择与验证 |
| --- | --- | --- |
| 混合示例在三个 daemon 的 `PreparePackage` 都返回非法清单。以前直接构造 local runtime，完全跳过了这一层。 | 单独加清单单测，或让真实安装器消费通过正式校验的归档。 | 拆成 Tool、模型、网盘三个包，每个包带本次构建的 wheel。测试依次执行打包、校验、从校验返回的字节解压安装、启动和业务请求，能够发现清单、依赖或运行时任一环节的失败。[daemon 验收](../packages/dify-plugin-async/tests/daemon/stdio_test.go) |
| 只有一个 worker 时，旧实现在 400 个过载请求中只回了 64 组拒绝就以 `QueueFull` 退出，连带中断已接纳的 storage 请求。 | 增大控制队列只会推迟溢出。逐条在 reader 中同步发送拒绝又会阻塞反向回包。 | 用独立任务发送有界队列中的拒绝。真实管道上 400 个拒绝都收到 error/end，在途 storage 成功，原会话 ID 可再次使用。[过载回归](../packages/dify-plugin-async/tests/test_connection.py) |
| 输入 EOF 发生时先取消了插件，插件的 `finally` 还能新发 storage 调用，进程继续等待已经无法抵达的响应。 | 缩短反向超时会误伤正常慢请求。先关闭 session 的反向入口可以在源头阻止这次等待。 | 确认 EOF 后关闭反向入口、唤醒等待者，再取消插件。在对照探针中，旧版等满 0.75 秒，新版没有发起额外调用，约 14 毫秒内写完终止帧并退出。[关停回归](../packages/dify-plugin-async/tests/test_connection.py) |
| 取消正在 `drain()` 的任务会放开写锁，字节还在管道缓冲中，后续任务又能写入。 | 常驻 writer 可以接收所有帧，每条消息都需要排队和确认。也可以只在管道出现背压时，把已提交写入的排空任务交给连接管理。 | 采用后者。慢读时完整交付，持续停读时按无进展窗口关闭，取消请求和取消 `Plugin.serve()` 均有实际管道回归。[输出回归](../packages/dify-plugin-async/tests/test_connection.py) |
| 文件下载失败时，HTTP 异常字符串把签名 URL 带入了插件的 error 帧。重定向的 Location 和响应体也可能含有凭证。 | 在通用日志中猜测敏感参数名，或在文件 HTTP 边界生成可安全传递的错误。 | 文件层保留操作、异常类别及可用的状态码，只把这些信息带入协议。错误用例同时检查初始 URL、重定向和供应商内容。[文件与 HTTP 回归](../packages/dify-plugin-async/tests/test_http_policy.py) |
| 模型流把配置中的字面换行当成普通字符，标为 SSE 的裸 JSON 与单个 data 前缀的多行 JSON 也会丢失内容。 | 按供应商或 Content-Type 选择不同解析器，或统一切分记录，再按记录内容解释事件。 | 同一 Content-Type 有多种已用格式，因此采用统一解码。支持配置分隔符、跨块换行、多个 data 字段与裸 DONE，提前截断仍失败。[协议回归](../packages/dify-plugin-async/tests/test_model_protocol.py) |
| 有效响应的 `error: null` 被误判，非流响应和拼好的流式工具调用又能把无函数名或参数不完整的记录交给下游。 | 逐分片验证会拒绝合法的后续补全。也可以先拼好调用，在流式与非流式共用的出口验证。 | 统一检查模型错误值，再检查完整工具调用。合法文本、分片参数和缺少 ID 的有效函数得以交付，截断参数和孤立 ID 不会变成工具调用。[模型输出回归](../packages/dify-plugin-async/tests/test_model_protocol.py) |
| 模型凭据探测把 HTTP 或网络异常类名直接写入协议，Dify 无法按凭据失败处理。 | 全局转换所有模型异常，或只在验证入口映射探测失败。 | 在验证入口产生 `CredentialsValidateFailedError`，保留普通模型调用的错误语义。真实 401、供应商错误对象和断线都得到该类型，错误消息不含密钥或端点。[凭据回归](../packages/dify-plugin-async/tests/test_model_protocol.py) |
| schema 查询与推理各自找模型配置，推理遗漏声明的价格，自定义 OpenAI 兼容模型又可能返回空 schema。 | 在用量函数补读 YAML，或把声明与自定义模型的解析交给同一异步入口。 | 每个请求解析自己的模型 schema，查询、流和非流计价都使用该规则。同样的 7 个输入和 5 个输出，按声明计费为 0.0230000 CNY，未定价的预定义模型为 0 USD，自定义示例为 0.34 EUR。测试另检查舍入和跨请求隔离。[schema 与计价回归](../packages/dify-plugin-async/tests/test_model_schema.py) |
| `NO_PROXY=.localhost` 在原 Requests 路径的根域名匹配错误，HTTPS 代理握手也遗漏了该来源的私有 CA。 | 预生成静态路由或让全局环境影响整个客户端，或在每次请求与重定向时按实际目标选择代理。 | HTTPX2 的公开 transport 按需建立连接池，对代理和目标分别设置信任。回环测试确认实际路由，两端由不同 CA 签发，缺少任一端对应的 CA 都会失败。[代理与 TLS 回归](../packages/dify-plugin-async/tests/test_http_policy.py) |
| 旧实现把空 NETRC 当成未设置，忽略 `~`。按大小写敏感的字典合并认证头，实际请求可能发出两条 Authorization。 | 全局清理环境并由各调用点删除冲突头，或在准备请求时集中处理凭据来源、字段名与优先级。 | 共用入口按来源读取 NETRC、展开显式路径并按主机选凭据，合并头时统一字段名。真实服务核对了收到的值及条数。[认证回归](../packages/dify-plugin-async/tests/test_http_policy.py) |
| daemon 在 `data.user_id` 传入调用者，旧异步实现创建 Session 时遗漏了它，网盘只能看到凭据。 | 逐个扩充浏览、下载参数，或在请求进入时将调用者绑定到 Session。 | 绑定到 `session.user_id`。相同凭据的两位用户各自看到自己的目录，示例允许下载自己的文件并拒绝访问另一位用户的目录。Go 验收也从正式包读到了传入用户的 bucket。[网盘回归](../packages/dify-plugin-async/tests/test_drive.py) |
| 根目录的 `just test` 仅在没有参数时调用异步套件。显式选择异步文件又会由同步解释器导入同名 conftest，导致收集失败。 | 让使用者手工挑选入口，或由一个入口把选择器交给对应的解释器。 | 根命令支持全量、共用筛选条件及跨套件的文件和节点，分别使用各自环境。用 pytest 自身区分选项值与测试选择器。[测试入口](../scripts/run_tests.py) |

daemon 0.6.10、0.6.14、0.6.15 均通过三类插件的默认与镜像安装，共 18 组。
每组都检查插件实际导入的 SDK 来自解压目录内的 wheel。
Tool 完成并发反向调用和会话复用，模型返回 daemon 可解码的 schema，网盘返回调用者的 bucket。
镜像路径在测试中使用 PyPI 的 simple 索引触发 daemon 的 requirements 安装分支。
这些检查使用 Linux 宿主上的真实 daemon 本地安装器和子进程，完整产品的 API、数据库、worker 与生产镜像见阶段 C/D。

额外请求头中出现多种大小写的 Authorization 时，显式 `api_key` 始终生成唯一的 Bearer 头，匹配当前主机的 NETRC 条目仍可接管认证。[Requests 认证规则](https://requests.readthedocs.io/en/latest/user/authentication/#netrc-authentication)
模型和上传的 136 组代理路由选择与 Requests 2.34.2 一致。
File 下载采用 HTTPX2 对显式 NO_PROXY CIDR 的解释，目的地址在网段内即直连。
在相同回环条件下，HTTPX 0.28.1 曾将请求送往代理。[路由、双层 TLS 与签名文件回归](../packages/dify-plugin-async/tests/test_http_policy.py)

写入管道后取消等待不会撤回已提交的字节，因此由连接持有排空任务。
真实停读管道上连续取消五次 128 KiB 写入，修复前 asyncio 缓冲由 65,549 增至 589,889 字节，修复后保持 65,549 字节，恢复读取后帧顺序正确。[Python 3.12 Streams](https://docs.python.org/3.12/library/asyncio-stream.html#asyncio.StreamWriter.drain)
SSE 的换行和多个 data 字段按协议解释，另外保留已发布模型插件实际使用的裸 JSON 和单个 data 前缀的多行 JSON。[WHATWG 事件流规范](https://html.spec.whatwg.org/multipage/server-sent-events.html#parsing-an-event-stream)
27 项模型协议用例中，修复前失败 21 项，修复后全部通过。[流与凭据校验用例](../packages/dify-plugin-async/tests/test_model_protocol.py)
自定义 schema 支持异步查询，官方 Replicate 插件的参数规则需要从远端读取模型版本。[Replicate 模型实现](https://github.com/langgenius/dify-official-plugins/blob/e85e8206f016aaf62bd7aeab0961915fc92f4326/models/replicate/models/llm/llm.py#L142-L172)

CPython 3.12.13 和 3.13.15 分别通过根目录 1,833 项测试和独立包 61 项测试。
根命令对跨套件选择器保留两组 JUnit 结果，全部未命中返回 5，无效节点返回 4。
同步 SDK 和异步 SDK 的 wheel 与 sdist 均可构建。

复现 stdio、模型、网盘、HTTP 和真实归档验收可使用以下入口。

```bash
just check
just test -q
just test --collect-only -q
just test -q packages/dify-plugin-async/tests/test_connection.py
just build-async
just test-async-daemon /path/to/dify-plugin-daemon
```

### 11.6 2026-11-27 的外部协议与产品验收

以 PyPI 的 `dify-plugin==0.11.1` 为对照，给隔离的两个 SDK 进程发送相同请求，同时核对 daemon 和 Dify 调用方实际取得的数据。
保留有业务意义的顺序、空字符串、空数组、显式 null、缺失字段、异常类型和终止事件。
随机 ID 检查格式及跨帧的引用关系，运行时长和堆栈行号按各自进程的实测值记录。
安装和执行使用本机独立测试项目，供应商 HTTP 由可控服务响应，Dify API、Celery worker、daemon、PostgreSQL、Redis、插件子进程和文件存储均实际运行。[部署与复跑说明](../packages/dify-plugin-async/tests/dify/README.md)

| 核对位置 | 实际输入与结果 |
| --- | --- |
| 冷安装 | 同一份 Tool、模型、网盘归档分别走默认 frozen 和镜像 requirements 安装。0.6.10、0.6.14 和 0.6.15 的官方 Linux/amd64 镜像共 18/18，均使用镜像内 Python 3.12.3。宿主 Python 3.12.13 使用三个镜像原配 uv（0.12.2、0.13.6、0.13.7）和实际出网代理再通过 18/18。每个独立环境均比对安装后的 SDK 文件字节、就绪与业务帧；宿主不带已有代理时，0.6.15 曾在下载依赖阶段两次触及 120 秒无进展超时。[安装与镜像摘要](../packages/dify-plugin-async/tests/daemon/README.md) |
| 启动声明和顺序 | 对同一 SearXNG、LongCat、Google Drive 官方 manifest，发布版和异步版的第一帧逐字节一致。两个 Tool provider 和一个模型共存时，两版都先发 manifest，再按 Tool、Tool、Model 的顺序逐条发注册日志，然后发 heartbeat。归一化日志时间戳后，整段 1,403 字节相同；纯 Drive 在声明后直接发 heartbeat。[启动基准](../packages/dify-plugin-async/tests/test_tool_outputs.py) |
| Tool 正向及反向 | 以 0.11.1 子进程产生的 31 帧核对文本、JSON、链接、变量、日志、检索结果、blob 与终止。31 组反向调用对照中，30 组输出相同，一组损坏的工具调用保留错误类型和缺失字段，新版诊断省略输入原文。在同一会话先发送错误，再送已结束调用的迟到回复，后续存储请求仍只收到自己的结果。[正向测试](../packages/dify-plugin-async/tests/test_tool_outputs.py) · [反向测试](../packages/dify-plugin-async/tests/test_reverse_contract.py) |
| Tool 元数据和凭据 | 同一份官方 SearXNG 0.0.12 插件分别运行签名原包（SDK 0.9.0）、0.11.1 与异步版。三个已安装 provider 的完整声明相同。各自执行 9 个分发用例和 3 个使用已存凭据的 inner API 用例，核对有结果、空结果、已有查询串及供应商拒绝。0.11.1 及候选在失败时均提供类型和 traceback。动态参数另外经过真实 daemon 与产品管理器解析，保留翻译、选项、默认值及详细凭据结果。[官方样本及步骤](../packages/dify-plugin-async/tests/dify/searxng.md) |
| Tool 入参 | 用 Dify 生成的单个 Tool selector、同类数组、文件与任意 JSON 容器逐帧比较。只在标记和容器类型符合公开合同的位置构造对象。所选工具可直接传给反向 LLM，保留选项、必填项和日期范围的结构，坏参数保留失败与结束顺序。[入参回归](../packages/dify-plugin-async/tests/test_tool_actions.py) |
| 正向模型 | 同一份 LongCat 源码分别用其原始 0.10.2 锁、0.11.1 和异步版运行。核对声明、凭据校验、完整流与非流 JSON、索引、finish reason 和模板翻译。对 401、429、503、两种解析错误、供应商错误体、提前 EOF 和断线共 9 种情况核对 Dify 实际异常。连接断线均为 `InvokeServerUnavailableError`，其诊断文本来自各自 HTTP 库。[产品测试](../packages/dify-plugin-async/tests/dify/longcat.py) |
| 新旧混跑和持久化 | 0.11.1 Tool → 异步 Tool、异步 Tool → 0.11.1 Tool 均经过 Dify 再分发。异步侧通过公开的 `Session.invoke("tool", ...)` 调用。另从异步 Tool 反向调用已安装的 LongCat，流与非流均返回 `hello world`，计费为输入 1,111、输出 222 token、USD 0.0005997。存储验证跨租户隔离、同一外部用户的 EndUser 映射和错误后复用。[产品调用](../packages/dify-plugin-async/tests/dify/tool.py) |
| 升级与回退 | 同一 author/name 从同步插件 0.1.0 升到异步插件 0.2.0，再用原归档回退到 0.1.0。实际进程报告对应 SDK，两次切换后均能读到原存储，回退还能读到异步版写入的键。凭据 ID 和插件读到的凭据摘要相同。最终一轮在管理 API 报告回退完成后出现 11 次暂时错误，17.121 秒后首次成功读取；此前两轮分别为 13.080 和 32.250 秒。写操作各执行一次。[复跑与就绪观测](../packages/dify-plugin-async/tests/dify/upgrade.md) |
| 旧版官方包 | 另在独立工作区安装智谱 0.0.37 的 Marketplace 签名原包，实际进程加载 SDK 0.11.0。经产品模型客户端查到上下文大小 204,800，中英文三组输入返回 6、11、16 个 token，空凭据返回 `CredentialsValidateFailedError`。这些检查可离线运行。[样本摘要和复跑](../packages/dify-plugin-async/tests/dify/zhipuai.md) |
| 公开 Workflow API | 分别发布读取与写入工作流，用相同输入对两版执行阻塞和 SSE 模式下的缺键、写入和读回，共 12 次。逐项比较中间 text_chunk、选择器、节点输入输出、错误和最终结果。SSE 缺键为 6 个事件、写入 9 个、读取 10 个，其中读取的最后一个文本片段为空。按 run ID 查公开详情和 PostgreSQL，可核对全部 12 条终态。[公开工作流测试](../packages/dify-plugin-async/tests/dify/workflow.py) |
| 停止和并发 | 正常、主动 stop、客户端自行断开三条产品路径每版分别观察到 14、6、5 个公开事件。主动 stop 返回 200，落库为 stopped；只断开 SSE 时保持 running，放行尾片后变为 succeeded。供应商静默 1 秒期间两版 TCP 连接都仍在，另一个请求可用。并发负载每版运行 768 个短请求和 1 个长请求，最多 32 个会话交错，各得 3,845 个 stream、769 个 end、0 个 error。设置 MAX_REQUEST_TIMEOUT=1 的 stdio 长流仍在约 2 秒时交付尾片，结束时两版 FD 数均回到基线。[停止与负载复跑](../packages/dify-plugin-async/tests/dify/stop/README.md) |
| 网盘 Pipeline | 在 1.17.1/.10、1.18.0/.10、1.19.0/.14、1.20.0/.15 上分别实际运行草稿和已发布 Pipeline，共 64 个公开 HTTP 用例及 16 个单独给消费者传入有效凭据的对照。核对网盘节点、PostgreSQL 的 ToolFile，以及签名 GET 的文件字节。原样签名 Google Drive 0.1.19 使用 SDK 0.11.1，云端元数据和文件由本地 Google 接口返回。[各版本的输入、结果和复现步骤](../packages/dify-plugin-async/tests/dify/drive.md) |
| TLS 资源回收 | 使用真实 CA、直接 HTTPS 和经 HTTPS 代理的 CONNECT，24 对发布版 HTTP 合同相符。锁定的 HTTPX2/HTTPCore2 2.16.2 在全部 29 个检查中通过 20 个、失败 9 个。直连握手取消后对端可收不到 EOF，CONNECT 握手失败或取消后，同一个单连接池的下一请求可出现 PoolTimeout。上传中与读取响应时取消的 12 项均通过。[严格验收](../packages/dify-plugin-async/tests/acceptance/tls_release.py) |

选用显式的协议模型后，翻译键、Tool 选择器、模型结果和启动声明由各自的生成或解析入口统一处理。
模型查找同时使用 provider 和 model_type。仅声明 LLM 的插件收到 embedding 的 schema 或凭据请求时，0.11.1 返回 `KeyError → end`；早期候选却返回 LLM 的声明或验证成功。以已声明的类型查找模型后，正常 LLM 调用及未声明类型的失败各自保留。
token 估算独立于供应商 HTTP 请求的组装。用 LongCat 的真实配置核对缺省 chat、显式 completion、工具、历史消息及多模态提示共 11 组，结果与 0.11.1 逐项相同。例如带工具的 completion 样本在 0.11.1 与异步版均为 17，而原插件的 0.10.2 锁返回 20。
业务数据的校验在获得 session ID 后执行。有效信封中出现不合法的 user_id 时，调用方能收到本次请求的 `ValidationError → end` 并继续复用该 ID。
网盘浏览和下载也在进入插件前校验请求，恢复合法分页的默认值、字段类型、缺字段和未知 datasource 的错误。
同一份空文件列表由插件返回原始字典时，两版均省略未经赋值的分页字段；由插件返回声明的响应模型时，两版均发送显式的 `next_page_parameters: null`。
异常包恢复 `args.traceback` 和模型异常的 `args.description`，使用当前异常描述，单个业务错误后仍然按 `error → end` 结束。
堆栈保留文件、函数、行号及异常文本，省略源码行和嵌套供应商异常中的凭据；错误帧超限时先缩短堆栈，尽量保留业务描述。
样例版本改用 `0.3.7`：之前的 `0.3.7-fix1` 在三版 daemon 中可安装，Dify 1.20.0 的产品入口对新旧 SDK 都会拒绝它。

stdio 已实现 Tool 的全部 3 个动作、Model 的 5 个动作和在线网盘的 3 个动作。
其余 27 个包括 Model 11 个、网站及在线文档 Datasource 3 个、OAuth 4 个、Trigger 6 个，以及 Agent、Endpoint 和 DynamicParameter 各 1 个。
已逐个向同一进程发送这 27 个 action，每次均为错误后跟一个 end，随后正常 Tool 调用成功。
动态参数查询与动态下拉选项是两个独立动作，后者和具名的反向 `session.tool` 接口仍在待迁移清单中。
发布版的 TCP 握手、声明与工具响应、serverless 的 HTTP 健康和流式调用均实际成功；候选设置 remote 或 serverless 会在启动时退出。[传输及镜像验收](../packages/dify-plugin-async/tests/daemon/README.md)

四套网盘组合使用对应 Dify 标签的 API、worker 和原配 daemon；1.20.0 另有固定官方镜像的整套 Dify 部署。
网盘在 1.17.1 实际使用 provider 的默认凭据。异步版默认发送单帧时，3 MiB 多 1 字节的文件可完整下载；启用分块后，旧产品对 7 MiB 报节点成功却没有文件。
1.18.0 与 1.19.0 的公开 Pipeline 会丢失已提供的凭据 ID，向 PostgreSQL 查询空 UUID，连 1 KiB 文件也在执行插件前失败，正式 Google Drive 和异步插件均可复现。
直接给同版产品的 DatasourceManager 有效凭据，单帧能落盘，分块仍为 `file=null`。
1.20.0 的 API 和 worker 能使用实际保存的分块配置，7 MiB 文件经签名下载逐字节相符；缺省配置在发送前报大小错误，未产生空文件。

普通测试从仓库根目录运行 `just check` 和 `just test -q`。
CPython 3.12.13 与 3.13.15 各通过 1,833 项同步套件测试；为 `DIFY_TEST_RELEASE_PYTHON` 指定独立的 0.11.1 环境后，异步套件在两个版本各通过 101 项。
同步覆盖率为行 96.97%、分支 93.33%，同步与异步发行包的 wheel、sdist 均构建成功。
最终 wheel 的 SHA-256 为 `4ae8df5cd6a7fdeb47ee0fd03616fdf1499147c046fe9d612dec2981561fbdef`。
Tool、Model 和 Drive 三份归档内嵌相同的 wheel，构建出的 wheel 与源码目录中的 21 个文件逐字节对应。
可安装的 Pydantic 下限从 2.10 调整为 2.11：2.10.0 会把实际协议中的 `en_US` 等字段写成 `en_us`，2.11.0 与锁定的 2.14.4 输出一致。[Pydantic 别名序列化](https://docs.pydantic.dev/2.11/api/config/#pydantic.config.ConfigDict.serialize_by_alias)
严格 TLS 检查单独执行 `just test -q packages/dify-plugin-async/tests/acceptance/tls_release.py`，11 月冻结包返回 1；异步发行流程需要以这条命令返回 0 作为发布条件。
两个上游修复单独套用时分别通过 24/29 和 25/29，同时套用才达到 29/29；此对照使用临时依赖副本，候选和锁文件采用已发布依赖。

### 11.7 2026-12-02 的依赖升级与协议复查

同步对照使用 PyPI 的 `dify-plugin==0.11.1` 和该版本仓库的依赖锁，异步候选 wheel 的 SHA-256 为 `a9223e011ef8d1e6f51a6e46ad292ccb0692ff308584e80698a06e746fd6b899`。
重新从 sdist 构建得到相同的 wheel，包内 21 个源文件与本地源码逐字节一致。

| 边界 | 现场与本轮处理 |
| --- | --- |
| Tool 与注册 | 0.11.1 和候选产生的 37 个标准化帧一致。直接构造的 blob 会正确分块，daemon 0.6.16 将 8,193 字节还原为原文件；未知类型返回错误和结束帧。无凭据校验的 provider 可以启动，只有显式请求校验才报错。声明模块可重导出唯一具体实现。官方仓库快照中 155 份 Tool manifest 的解析和 JSON 字段顺序一致。[协议样本](../packages/dify-plugin-async/tests/tool_outputs.jsonl) · [官方插件快照](https://github.com/langgenius/dify-official-plugins/tree/34b830a9) |
| 模型响应与计费 | 用实际发出的工具定义估算缺失的用量。供应商未收到工具时，流式和非流式的提示计数都从 24 回到发布版的 8。空 completion 恢复为 0 个输入 token。旧式函数结果保留供应商给出的 ID 并按该模式计费。聊天提示中带音频或文档仍能发出支持的内容，供应商返回与请求模式不符的结果时正确报错。[模型测试](../packages/dify-plugin-async/tests/test_model_protocol.py) |
| 模型产品验证 | Dify 1.20.0、显式配置的 daemon 0.6.16、三个租户实际安装 LongCat 1.0.2，分别使用原插件锁 0.10.2、发布版 0.11.1 和本轮 wheel。五个动作、11 组计数和 10 类供应商错误通过。混合提示的流式与非流式结果均为 24 个输入、2 个输出 token，价格 USD 0.0000096。另用两个实际安装的模型包对照五个 LongCat 固定配置不能触发的样例，覆盖禁用工具、空 completion 和旧函数模式。[产品用例](../packages/dify-plugin-async/tests/dify/longcat.py) |
| HTTP 与网盘 | 签名上传经 307 保留 POST 内容，经 303 到回执页时清除 multipart 类型，供应商由 415 恢复为 201。恢复空小写 `no_proxy` 对大写配置的回退，以及缺少用户主目录时的 NETRC 查找行为。已启用分块的小文件因自定义帧上限无法发送时，错误显示实际编码大小和上限。[HTTP 测试](../packages/dify-plugin-async/tests/test_http_policy.py) · [网盘测试](../packages/dify-plugin-async/tests/test_drive.py) |
| 会话与资源释放 | 工具返回或抛错后先关闭反向入口，再发送终止帧。管道断开时释放尚未开始执行的请求。并发超过 8 项时，等待者与工作线程持有信号量直到工作结束，关闭的事件循环可被回收。[连接测试](../packages/dify-plugin-async/tests/test_connection.py) · [生命周期测试](../packages/dify-plugin-async/tests/test_lifecycle.py) |
| daemon 与旧产品 | 最新 daemon 0.6.16 在宿主运行其真实安装器与 stdio，Tool、模型和网盘的默认及镜像安装路径通过 6/6。Dify 1.20.0 的原配仍是 0.6.15。丢失凭据 ID 与无法还原网盘分块的两项产品修复都从 1.20.0 起发布，旧版没有回移。升级插件依赖无法改变旧 Pipeline。[0.6.16 发行记录](https://github.com/langgenius/dify-plugin-daemon/releases/tag/0.6.16) · [原配 Compose](https://github.com/langgenius/dify/blob/1.20.0/docker/docker-compose.yaml) · [凭据修复](https://github.com/langgenius/dify/pull/46114) · [分块修复](https://github.com/langgenius/dify/pull/46126) |
| 同 ID 升级与回退 | 在 Dify 1.20.0 和 0.6.16 官方 amd64 镜像上，实际运行的 SDK 依次为 0.11.1、候选、原包 0.11.1。凭据和两版互写的存储均保留。管理任务完成后，初装、升级与回退分别在 0.045、0.008、7.035 秒后首次读到正确身份；回退期间一次只读调用失败。以上是本次观测值，恢复业务以成功调用判断。[回退用例](../packages/dify-plugin-async/tests/dify/upgrade.py) |

PyPI 中 AnyIO 4.16.0、Pydantic 2.14.4、pydantic-settings 2.16.3、tiktoken 0.14.0、PyYAML 6.0.4 和 certifi 2026.11.20 均与异步锁一致。
当日另查到 packaging 26.4；与 12 月 2 日锁定的 26.3 对比，二者对正常版本、alpha 版本和历史的 `0.3.7-fix1` 给出相同解析结果。[packaging 发行记录](https://packaging.pypa.io/en/stable/changelog.html)
持续集成现在从独立环境启动发布 wheel，把之前只在本地显式启用的 10 个反向协议对照也纳入 Python 3.12 与 3.13 两组检查。[CI 配置](../.github/workflows/test.yml)
CPython 3.12.13 与 3.13.15 各通过 1,833 个同步测试和 119 个带发布版对照的异步测试。`just check`、异步源码类型检查、两套分发的构建均通过。
本轮分别执行同步覆盖率检查和异步测试；同步覆盖率为行 96.97%、分支 93.33%。
当日运行了 29 项 TLS 检查，其中 9 项失败。
三项重定向 Cookie 对照中，普通路径和长查询参数均通过，只有超长目录触发了上游限制，处理决定见 §12.1。

### 11.8 2026-12-03 的依赖下限与安装验证

当日较早构建的候选有 8 项运行依赖、4 项开发依赖及单独的构建后端，下限取当时 PyPI 可安装的最新正式版。
HTTPX2 的下限为 2.17.0，该版本在 Linux 上精确依赖 HTTPCore2 2.17.0。锁内的 35 个第三方包均已与 PyPI 逐项核对。[项目声明](../packages/dify-plugin-async/pyproject.toml) · [依赖锁](../packages/dify-plugin-async/uv.lock) · [HTTPX2 发行元数据](https://pypi.org/pypi/httpx2/2.17.0/json)
已核对 wheel 的全部 `Requires-Dist` 和源码包中的 `pyproject.toml`。在全新环境安装 wheel 后，`uv pip check` 通过；显式要求 HTTPX2 2.16.2 时，解析器正确拒绝安装。
从源码包通过 PEP 517 重建得到相同的 wheel，SHA-256 为 `729fdc80558395aaa30a4588dd8105f8f0409a97d47561f8719f703456578d5f`。
Python 3.12 的同步套件通过 1,833 项和 8 个子测试。Python 3.12 和 3.13 的异步套件各通过 119 项，daemon 0.6.16 的三类插件在默认与镜像安装路径通过 6/6。
当日复跑了 §11.7 的 32 项检查，结果与 12 月 2 日相同。

同日落实模型参数透传与 Tool 凭据枚举后，复测所用异步 wheel 的 SHA-256 为 `83e91fbf7729a096d61b0ef54b25b7ea6fd44f24096825ce944f26cd9d7afd96`。
Python 3.12 通过 1,833 项同步测试和 8 个子测试，Python 3.12 与 3.13 各通过 127 项异步测试。
Dify 1.20.0 的模型客户端经 daemon 0.6.16 调用三套已安装的 LongCat 包，核对了正常响应、供应商报错和本轮选择透传的参数。另用同一端点对照了字段缺失和带指纹的响应，结果见 §12.1。
将模型客户端实际收到的五次供应商异常交给 Dify 的 Chat 流式响应转换器，生成的 `error` 事件均保留原因 `temperature must be at most 1` 和供应商错误码 `out_of_range`。

### 11.9 2026-12-03 的正向动作验收

本次为 Endpoint、Trigger 和 OAuth 的内层 HTTP 增加直接依赖 Werkzeug 3.1.9 与 h11 0.16.0。
冻结时的 10 项直接运行依赖、4 项开发依赖和构建后端均已按 PyPI 的最新正式版核实。

对照程序从已安装的 PyPI `dify-plugin==0.11.1` 中读取实际注册的路由，并在两个独立的 Python 进程中运行插件。
两版使用相同的 YAML、请求和业务输入。
每个动作均检查成功响应的所有字段与帧顺序，并单独发送缺少必填字段的请求，核对错误类型、缺失字段及唯一的结束帧。
可以从仓库根目录运行 `just test-async-forward <发布版解释器> <候选 wheel>` 重做对照。[逐帧对照](../packages/dify-plugin-async/tests/acceptance/forward_actions.py)

| 正向动作 | 数量 | 已核实的行为 |
| --- | ---: | --- |
| Model | 16 | 凭据、schema、调用、计数、轮询状态、多模态、语音和审核。 |
| Datasource | 6 | 凭据、网站抓取、在线文档列表与正文、网盘浏览与下载。 |
| Trigger | 6 | 凭据、分发、事件执行、订阅创建、刷新与删除。 |
| OAuth | 4 | 授权 URL、回调兑换、续期、撤销。 |
| Tool | 3 | 调用、凭据校验、运行时参数。 |
| Agent strategy、Endpoint、Dynamic parameter | 各 1 | 策略消息、HTTP 请求与响应、动态选项。 |

daemon 会校验清单中的插件类别，实装检查使用官方 0.6.16 CLI 分别打包为 8 个插件。
四个官方 Linux/amd64 镜像使用字节相同的八个归档，各自校验清单、创建环境、安装和启动插件。
Go 测试对端在每个版本的本地运行时先送缺参请求，再送合法请求，分别核对错误、成功数据和结束帧。[打包用例](../packages/dify-plugin-async/tests/acceptance/forward_packages.py) · [daemon 对照](../packages/dify-plugin-async/tests/daemon/forward_test.go)

| daemon | 镜像 Python / uv | 插件安装 | stdio 正常 / 缺参 | 管理 API 能发起的动作 |
| --- | --- | ---: | ---: | ---: |
| 0.6.10 | 3.12.3 / 0.12.2 | 8/8 | 38 / 38 | 37 |
| 0.6.14 | 3.12.3 / 0.13.6 | 8/8 | 38 / 38 | 38 |
| 0.6.15 | 3.12.3 / 0.13.7 | 8/8 | 38 / 38 | 38 |
| 0.6.16 | 3.12.3 / 0.13.10 | 8/8 | 38 / 38 | 38 |

Dify 1.17.1 和 1.18.0 原配的 daemon 0.6.10 允许通过管理 API 生成授权 URL、兑换和刷新凭据，撤销路由返回 HTTP 404。
通过该版本的 HTTP 入口请求详细 Tool 凭据校验，服务只收到 provider 和凭据，结果只含布尔值 `result`。
撤销和详细凭据校验从 daemon 0.6.12 起提供。
0.6.14、0.6.15 和 0.6.16 均有撤销路由及相应服务调用。[0.6.10 路由](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.10/internal/server/http_server.gen.go) · [0.6.14 路由](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.14/internal/server/http_server.gen.go) · [凭据接口变更](https://github.com/langgenius/dify-plugin-daemon/pull/838)

交叉复核另外覆盖了重复声明后的实现选择、OAuth 同名来源、带重复头的回调、二进制和多模态数据、流中异常、取消清理及后续会话恢复。
未知动作按发布版产生一个结束帧。
正常动作校验失败或业务异常时，保留原有错误类型与结束顺序。
公开的模型接口接受正式版的异步 `_invoke`、`_invoke_multimodal` 和轮询 hook。
插件可通过类型化的消息和 schema 读取角色、定价和参数规则。
独立复核读取了官方插件快照 `008c7891` 中 74 个模型提供方的 2,006 条模型声明，两套 SDK 的序列化结果和顺序逐项相同。
具名反向调用 `session.tool` 已补齐，提前关闭会释放未消费的反向回复。[反向测试](../packages/dify-plugin-async/tests/test_reverse_contract.py)

在 Dify 1.20.0 的实际客户端中回放两套插件的输出，daemon 0.6.16 负责生成 SSE，本地 HTTP 服务负责传输。
21 组产品结果一致，覆盖非 LLM 模型、Notion 分页与正文、Trigger 回调、订阅和错误。
另有 9 组 Endpoint 结果经过 daemon 的 HTTP 解码与写出，调用方收到的状态、响应头及正文字节一致。

正向动作完成时的 wheel 为 `cef40a7de3f356aff81d25b71be629579ee6f5bb90cfdc7a406dba024305a10b`，两个解释器各通过 210 项异步测试。
采用 §12.2 的本地取消行为后，复验的候选 wheel 为 `677ab3bd2b89805621140fbff5488b13af293558bdaa0329d588e714eb2c82aa`，由对应 sdist 独立重建后逐字节一致。
Python 3.12.13 和 3.13.15 分别安装该 wheel 后，异步测试各通过 215 项。
四款官方镜像再次用同一批新归档完成 32 次安装，152 次缺参调用和 152 次正常调用全部通过。
另在真实 Tool、Endpoint 和 Trigger 上复验了流中取消，已送出的首块和响应头得到保留，每个被取消的请求只收到一次 `CancelledError → end`，并发请求继续完成。
同步 SDK 在两个解释器上各通过 1,833 项测试和 8 个子测试。

TTS 的帧携带有序的十六进制音频，MIME 随帧保留。
上游 HTTP 分块经 TCP 分段到达时，候选可能把同一段音频分作多个响应帧，连续解码得到相同字节。
插件也可一次返回 `bytearray` 或 `memoryview`。
对非数组的 LLM 消息列表，候选在所属会话返回一个 `ValidationError` 后结束。
另外比较的 2,030 组输入变体中，1,961 组的业务结果或归一化错误相同，33 组错误归到所属会话，26 组错误诊断的下标或模型名有变化，10 组体现了已选择的供应商参数透传。
HTTP 客户端报错的文字随底层实现变化。[适配器测试](../packages/dify-plugin-async/tests/test_openai_model_types.py)

### 11.10 正向动作复核中的真实业务差异

用上一轮 wheel `677ab3bd…` 与发布版 0.11.1 分别启动插件，把同一份输入交给插件作者的代码，再比较供应商请求、费用、文件字节和会话终止帧。
下列差异在 38 个动作的基础样例通过后仍能复现。

| 场景 | 修复和验证 |
| --- | --- |
| Tool、Agent 和 Datasource | stdio 使用与发布版相同的 Pydantic JSON 编码，具名反向 Tool 可以转发嵌套文件、选择器、日期和定点数，网盘分页保留日期游标。插件可以直接读取消息的枚举、日志 ID、文本和 JSON。Agent 或在线文档转发本地 Tool 的 4 MiB 文件时，512 个数据块及一个空结束块可完整还原文件。网盘下载继续按第 3.2 节约定的接收端能力选格式。[反向调用](../packages/dify-plugin-async/tests/test_reverse_contract.py) · [Agent](../packages/dify-plugin-async/tests/test_agent.py) |
| 模型作者和供应商 | 流与非流都按插件定义的价格计费，同一组 5 个 token 在两套插件都返回 10 EUR。子类可以修改模型声明和非流结果，附件及推理历史能通过供应商自定义的消息转换。补回已声明的 JSON/XML 模板、参数别名和必填默认值，供应商自有字段可继续透传。用官方华为云代码和文心模型声明对受控 HTTP 端点验证。[计价与声明](../packages/dify-plugin-async/tests/test_model_metadata.py) · [模型协议](../packages/dify-plugin-async/tests/test_model_protocol.py) · [供应商请求](../packages/dify-plugin-async/tests/test_http_calls.py) |
| Endpoint 与 Trigger | Werkzeug 的关闭回调在原请求任务执行，可以重置该请求的 ContextVar。同步响应迭代器使用同一个工作线程读取和收尾，八个并发 SQLite 流均可完整交付。Trigger 调用响应自定义的编码方法，gzip 回调的头和压缩正文一致。[HTTP 响应测试](../packages/dify-plugin-async/tests/test_endpoint_actions.py) |
| 文件和音频 | 上传成功的回执按 HTTP 字符集读取。非 LLM 适配器恢复各自的供应商 I/O 超时。stdio 输入默认上限增至 128 MiB，容纳 Dify 1.20.0 独立语音入口接受的 30 MiB 录音，以及默认工作流 ASR 工具接受的 50 MiB 音频经十六进制编码后的请求。连接在空闲前释放已解析的输入，daemon 的输出帧上限独立生效。[语音请求](../packages/dify-plugin-async/tests/test_model_actions.py) · [文件回执](../packages/dify-plugin-async/tests/test_file_upload.py) · [Dify 录音入口](https://github.com/langgenius/dify/blob/1.20.0/api/services/audio_service.py#L187-L195) · [工作流 ASR](https://github.com/langgenius/dify/blob/1.20.0/api/core/tools/builtin_tool/providers/audio/tools/asr.py#L39-L53) |
| 验收可信度 | 差分验收核验已安装的正式 SDK，读取最后一个动作之后的输出并检查候选进程退出。向最后一次请求加入第二个 `end` 时，Python 和 Go 验收均会失败。根测试入口按两个套件合计的失败数和覆盖率判断结果，异步节点名可直接回放。[stdio 验收](../packages/dify-plugin-async/tests/acceptance/forward_stdio.py) · [daemon 验收](../packages/dify-plugin-async/tests/daemon/forward_test.go) · [测试入口回归](../tests/test_suite_runner.py) |

最终 wheel 的 SHA-256 是 `ec8a3dbec7f1c5ff0865b38a9ff6ebe421aea8cbfb1c7cb2e9cbafdd7d7b37f1`，从同一份 sdist 重新构建得到相同字节。
Python 3.12.13 和 3.13.15 分别从独立环境安装该 wheel，异步套件各通过 246 项。
四个官方 daemon 镜像各安装同一批 8 个插件，合计 32 次冷安装、152 次缺参请求、152 次正常请求。
每个版本都在各自的编译产物中按 0.11.1 核验字段、数值表示和终止顺序。
0.6.10 的 OAuth 撤销覆盖范围仍是本地 stdio，该版没有相应的 HTTP 管理路由。[镜像复验方法](../packages/dify-plugin-async/tests/acceptance/README.md)

Dify 1.20.0 的内置工作流 `audio/asr` 经实际模型 HTTP 客户端、daemon 0.6.16 和已安装插件读取了恰好 50 MiB 的 PCM WAV，得到 1,638 秒。
前后的短录音均返回 3 秒。
独立语音入口对 30 MiB 样本返回 983 秒，并在调用插件前按产品规则拒绝了 50 MiB 样本。
两条产品路径使用临时文件存储与租户模型选择，协议、安装与调用使用各自的正式实现。
这组顺序请求中，终版插件进程峰值约 257 MiB，末次调用后约 58 MiB。
12 月 5 日的并发实测见 §11.11。[产品的工作流调用](https://github.com/langgenius/dify/blob/1.20.0/api/core/tools/builtin_tool/providers/audio/tools/asr.py#L39-L53)

1,215 组 JSON/XML 分块对照的逐帧文本都与 0.11.1 一致，其中 965 组可解析成期望文档。
另有 250 组先收到只有角色的空分块，供应商随后在结束围栏后追加说明，两版都保留了说明，严格解析失败。
12 月 5 日采用首个非空正文决定解析模式，保留角色和工具调用等前导帧。
Werkzeug 的同步关闭回调若执行阻塞 I/O，会占用原请求所在的事件循环。
同步迭代器应在自己的线程内创建线程限定资源，需要等待 I/O 的清理可放在异步正文的 `finally`。
任务组错误帧列出子异常类型和发生位置，子异常的任意文本可能包含签名 URL，因而仅由顶层业务错误提供公开描述。[错误帧回归](../packages/dify-plugin-async/tests/test_connection.py)

### 11.11 结构化输出、并发语音和 HTTP 响应清理

2026 年 12 月 5 日以 0.11.1 正式 wheel 和上一版异步 wheel 为基线，在独立插件进程回放同一组模型输入。
新版按首个非空文本识别 JSON/XML 围栏，立即转交前导角色、工具、音频和用量等字段。
此前严格解析失败的 120 个 JSON 和 130 个 XML 均得到预期文档，其余 965 组的完整帧与 0.11.1 逐字段相同。
另有 18 个用例核对首块的即时交付、跨块围栏、空流、供应商异常和结束顺序。[模型实现](../packages/dify-plugin-async/src/dify_plugin_async/model.py) · [流式回归](../packages/dify-plugin-async/tests/test_model_protocol.py)

语音请求按块将十六进制内容写入可定位的临时文件，在调用模型前释放已解析的请求文本。
在 daemon 0.6.16 实际安装的插件中，分别让 1、2、4 个模型调用各持有一份 50 MiB PCM WAV 并同时等待，定稿包再复跑四路同时发起的场景。
四路同时发起时，插件等待模型的 RSS 从上一版约 458 MiB 降至约 64 MiB，进程峰值从约 557 MiB 降至约 261 MiB。
每份 WAV 共 52,428,800 字节，模型读到全部 52,428,756 字节 PCM，校验和一致并返回 1,638 秒。
四个临时文件结束后均已删除，文件描述符从 8 恢复到 8。
突发输入期间另一个短请求实测用时 227 ms，四个模型均已进入等待后用时 1.08 ms。
接收和解析单个完整的 stdio JSON 行仍会产生内存峰值。[语音回归](../packages/dify-plugin-async/tests/test_model_actions.py) · [临时文件和取消](../packages/dify-plugin-async/tests/test_model_modal.py)

stdio 每条连接的 `MAX_ACTIVE_REQUEST_BYTES` 默认 512 MiB，按活动正向请求的初始 JSON 行字节数计费，包含换行，结束时释放。
单帧读取限额 `MAX_INPUT_FRAME_BYTES` 默认 128 MiB，按终止 LF 之前的字节数判断。
例如上限为 128 字节时，128 字节的内容加一个 LF 可以读入，其活动请求额度为 129 字节。
这个默认值可同时接纳四个各约 100 MiB 的编码请求和普通小请求。
把限额设为 200 MiB 后，第一个 50 MiB 录音等待时，第二个收到本会话的 `BufferError` 和 `end`，期间短录音正常完成，释放配额后重试第二个录音成功。
反向应答使用独立的缓冲额度。[配置和入场控制](../packages/dify-plugin-async/src/dify_plugin_async/plugin.py) · [字节边界回归](../packages/dify-plugin-async/tests/test_connection.py)

OpenAI 兼容转录适配器从调用方文件的当前位置读取音频，把大于 64 KiB 的 multipart 请求体暂存到临时文件。
它在最终响应头到达后释放请求体。
准备期间收到取消时，适配器停止发起后续读取，等待在途读取完成并关闭临时文件后传播取消。
单独测量转录适配器进程向本地供应商发送四份 50 MiB 录音，供应商已收齐正文、尚未发出响应头时，进程 RSS 从约 257 MiB 降至约 65 MiB。
307 和 308 连续重定向的三次 POST 均带完整长度、相同音频和相同 multipart 字节。
当源文件每次只提供 16 字节时，读取 256 KiB 所需的线程池工作项从 16,385 个降至 129 个。
包含本地 HTTP 往返和结果解析的一次独立转录实测从中间候选的 585 ms 降至 18 ms。
在单次读取间检查取消，并限制每批的字节数和读取次数，以便其他请求取得工作线程。
入站音频和出站请求体在发送时可能各占一份临时存储，使用 tmpfs 时这些页也计入容器内存。[转录适配器](../packages/dify-plugin-async/src/dify_plugin_async/openai_model_types.py) · [供应商请求回归](../packages/dify-plugin-async/tests/test_openai_model_types.py)

Dify 1.20.0 的工作流 `audio/asr` 经 daemon 0.6.16 和定稿插件转录短录音、50 MiB WAV、短录音，依次返回 3 秒、1,638 秒和 3 秒。
独立语音入口转录 30 MiB WAV 返回 983 秒，50 MiB 请求按产品的 30 MiB 上限在调用插件前被拒绝。
同样的产品请求再经 OpenAI 兼容适配器发给本地转录服务，四份 multipart 的声明长度、实收音频字节和 PCM 校验和全部符合预期。[工作流 ASR](https://github.com/langgenius/dify/blob/1.20.0/api/core/tools/builtin_tool/providers/audio/tools/asr.py) · [独立语音入口](https://github.com/langgenius/dify/blob/1.20.0/api/services/audio_service.py)

Endpoint 和 Trigger 可以用 `call_on_close_in_worker(response, callback)` 登记允许跨线程的阻塞清理。
SDK 关闭正文后，在有界工作线程中按登记顺序运行这些回调，再在原任务执行 Werkzeug 的 `Response.close()`，以便普通回调重置原请求的 ContextVar。
八个工作线程全部占用时，排队和执行中反复取消都能等待清理完成，上传文件在此期间仍可读取，其他请求继续执行。
缓冲响应、流式响应、多值头和 Trigger 的 gzip 正文与上一版一致。[接口和示例](../packages/dify-plugin-async/README.md) · [关闭顺序和异常回归](../packages/dify-plugin-async/tests/test_endpoint_actions.py)

镜像、产品和供应商专项验收使用 wheel `752058c1606269869557a9b87ea2adfa9dab3885596d1541df970bae5d49040d`。
随后在 README 补充输入行的 LF 计数口径，最终 wheel 的 SHA-256 为 `bda110098ac6d615f948238581ca7f8acedd6b536660b32c3a99213416807a2b`，从对应 sdist 重建获得相同字节。
两个 wheel 的全部 39 个包文件和依赖声明逐字节一致，归档差异仅为 README 描述和相应校验记录。
Python 3.12.13 和 3.13.15 分别安装 wheel 后，含 0.11.1 对照的异步套件各通过 265 项。
同步套件在两个 Python 版本均通过 1,837 项及 8 个子测试，3.13 的运行将文件描述符软上限设为 4,096。
Python 3.12 上对异步包单独收集覆盖率，这 265 项测试覆盖 89.86% 的可执行行和 80.33% 的分支。
daemon 0.6.10、0.6.14、0.6.15、0.6.16 的官方镜像各测试 8 个插件和 38 个正向动作，共 152 次缺参请求与 152 次随后成功的请求，逐项核对业务值、错误和终止顺序。
32 个版本与插件组合中，31 个经公开 PyPI 冷安装成功，含下载超时后重试成功的 0.6.14 和 0.6.15 Endpoint。
0.6.16 的 Website Datasource 两次在下载依赖时触发 120 秒无进展超时。
在同一官方镜像使用本地 HTTP 包索引，逐项校验 24 份第三方 wheel 与锁文件的 SHA-256 后，这个插件在断开外网的容器内完成冷安装，两项动作均通过。[镜像验收方法](../packages/dify-plugin-async/tests/acceptance/README.md)

### 11.12 工具流、Endpoint 分帧与交付包复验

2026-12-07 在回环 HTTP 服务和独立 stdio 插件进程中，向发布版 0.11.1 与异步候选分别发送 33 组工具流。
候选的 30 组普通输入按函数首次出现的顺序交付工具 ID 和参数，覆盖并行续片、迟到的索引、单独一帧的 ID，以及空的函数占位。
其余 3 组让同一个 ID 对应不同索引，或让同一索引对应不同 ID。
0.11.1 接受了这三组输入，候选返回 `InvokeError`。
每个请求都收到一次 `end`。
在两个工具交替发送共 20,000 个参数分片的本地探针中，组装约 60 KB 参数的 Python 分配峰值从中间实现的 9.9 MB 降至 0.38 MB。[工具流回归](../packages/dify-plugin-async/tests/test_model_protocol.py)

Endpoint 按实际编码的会话 ID、响应头和换行计算帧长。
6 MiB 文件分别从同步和异步生成器发出，两次重组的文件均与原件相同，空块保留，最大完整帧分别为 5,242,879 和 5,242,880 字节。
在下一条进度消息发出时，两条路径均已释放文件读取的内存，取消后响应体和响应各关闭一次。[Endpoint 回归](../packages/dify-plugin-async/tests/test_endpoint_actions.py)

Embedding 在发出请求前检查上下文和批次上限。
重排接受空结果，拒绝指向输入文档以外的索引。
若供应商忽略正数 `top_n`，SDK 在排序后执行该上限。[模型适配器回归](../packages/dify-plugin-async/tests/test_openai_model_types.py)

Python 3.12.13 和 3.13.15 各通过 294 项异步测试，均启用发布版 0.11.1 的对照。
两版的行覆盖率分别为 90.35% 和 90.46%，分支覆盖率分别为 81.15% 和 81.24%，通过异步包的 90% 行和 80% 分支门槛。
同步 SDK 通过 1,838 项测试及 8 个子测试。[CI 工作流](../.github/workflows/test.yml) · [覆盖率检查](../scripts/check_coverage.py)

2026-12-07 当时候选 wheel 的 SHA-256 为 `c81dd08e3e505c797171c420d1bcf9fcd90d1d0df1d24ac3be20502903767de1`。
其中 40 个包文件与源码和 sdist 逐字节一致。
在 Linux 主机上使用 Python 3.12.13 和 uv 0.13.13 离线安装，daemon 0.6.10、0.6.14、0.6.15、0.6.16 各通过 38 个正常请求和 38 个错误请求，共 304 次请求、56 次安装就绪。
此次复验覆盖本地 stdio，历史产品和镜像验证对应的版本见 §11.6 至 §11.11。[38 个动作的协议对照](../packages/dify-plugin-async/tests/acceptance/forward_actions.py) · [daemon 验收](../packages/dify-plugin-async/tests/daemon)

2026-12-12 增加了[工具流](../packages/dify-plugin-async/tests/test_tool_calls.py)、[运行时输出](../packages/dify-plugin-async/tests/test_runtime_output.py)和[模型响应](../packages/dify-plugin-async/tests/test_model_responses.py)的回归测试。
当时在 Python 3.12.13 下通过 366 项异步测试（97.47% 行、94.81% 分支）与 1,838 项同步测试。

### 11.13 2026-12-14 取消、并行工具调用和产品协议复验

本轮在 Linux 上构建了 `dify-plugin-async 0.12.0a1`。
wheel 的 SHA-256 为 `92b5bd0264eb1c24530d9e1bfd53e125a36faa9c3cca507288fa8bd6699b7124`，包内 40 个文件与 sdist 及工作区源码逐字节一致。
测试使用同步发布版 `dify-plugin==0.11.1` 作为对照。

| 验证范围 | 结果 |
| --- | --- |
| 仓库与解释器 | `just check`、异步源码 `ty check src` 通过。同步测试 1,838 项通过。Python 3.12.13 与 3.13.15 的异步测试各 842 项通过。3.12 的行覆盖率为 97.53%，分支覆盖率为 94.87%。 |
| [正向协议](../packages/dify-plugin-async/tests/daemon/forward_test.go) | `just test-async-forward` 和 daemon 0.6.17 的 8 个实际安装包覆盖 38 个动作。每个动作都比较缺字段时的错误和随后正常请求的输出，检查终止帧及会话恢复。 |
| [安装与运行](../packages/dify-plugin-async/tests/daemon/stdio_test.go) | `just test-async-daemon` 在 0.6.17 上验证 Tool、Model、Drive 的默认安装与镜像安装。 |
| [工作流](../packages/dify-plugin-async/tests/dify/workflow.py) | Dify 1.20.0 与 daemon 0.6.15 通过双租户验证。同步与异步 Tool 分别通过阻塞和流式请求。12 次运行中，8 次读写成功，4 次读取不存在的键返回预期错误。响应和持久化记录一致。 |
| [网盘](../packages/dify-plugin-async/tests/dify/drive.py) | 同一环境的草稿与发布后的 worker 各通过 4 个场景。1 KiB 和 3 MiB 加 1 字节可直接下载。7 MiB 超出单帧限制时默认显式报错，启用分块后取回的文件与原件逐字节相同。 |
| Dify 产品解析器 | 分别调用 1.20.0 和 1.21.0 的 HTTP 序列化器、工具消息模型与严格分块合并器。中文请求头、二进制正文、重复响应头及工作流文件标记通过往返检查。每版对 Tool 和 Agent 各校验 5 种文件长度。1.21.0 的验证范围限于产品代码。 |

daemon 0.6.17 的[旧版补丁检测](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.17/internal/core/local_runtime/patch.go#L25-L47)只识别同步包名。
上述 6 次安装均记录了 `failed to get the version of the plugin sdk`，随后跳过旧版补丁，启动并完成调用。
单独在异步包环境执行 `ty check tests` 还有 103 条诊断，其中 53 条是缺少其他运行环境的导入，其余涉及模拟对象、故意构造的异常输入、类型标注等。

[取消与关闭测试](../packages/dify-plugin-async/tests/test_http_message.py)覆盖了在响应清理期间调用 `Plugin.cancel`、原任务恢复上下文、清理超时和异步迭代器释放。
[真实管道测试](../packages/dify-plugin-async/tests/test_connection.py)覆盖了插件在 `TaskGroup` 内产出数据时取消单个请求，检查同一连接的其他请求能够完成。
关闭生成器时只过滤异常组里的正常退出信号，真实子任务异常仍须传播。[Python TaskGroup](https://docs.python.org/3.13/library/asyncio-task.html#task-groups) · [AnyIO 清理](https://anyio.readthedocs.io/en/stable/cancellation.html#finalization)

[模型协议测试](../packages/dify-plugin-async/tests/test_model_protocol.py)检查了并行工具参数归属、迟到的 ID 与索引、主候选、计费和截断。
供应商明确报告 `finish_reason="length"` 时，适配器保留可用正文并丢弃本轮工具调用，以免发送不完整的参数。
[反向协议测试](../packages/dify-plugin-async/tests/test_reverse_contract.py)验证同一提供方的不同凭据、工作流文件标记和错误恢复。
工具可以读取 `meta.file`，但 Dify 1.20 和 1.21 的[文件转换器](https://github.com/langgenius/dify/blob/1.21.0/api/core/tools/utils/message_transformer.py#L158-L188)会跳过直接转发的文件字典。
需要向工作流交付文件时，应显式返回具有读取权限的文件内容。
本轮沿用第 12 节所述的外部 TLS 发布条件。

### 11.14 2026-12-14 精简异步 SDK 与兼容性复验

本轮以 §11.13 的工作区快照为基线，保留 Python 3.12 下限，复用已有的 AnyIO、Pydantic 和标准库。
37 个生产 Python 文件中有 24 个发生变化，源码从 10,793 行减至 10,378 行。
使用 Ruff 0.17.5 单独运行 C901，复杂度超过 10 的函数从 22 个降至 15 个。

- [工具调用](../packages/dify-plugin-async/src/dify_plugin_async/tool_calls.py)在收到分片时校验一次，重复的头信息与参数长度共用索引。按原批次回放仍能处理最后一片才绑定的 ID 和序号。
  在 Python 3.12 的 4 路并行、每路 4,096 片样例中，保留内存从约 168 KB 降至 157 KB。片长组合较多的短流可能占用更多索引空间。
- [反向调用](../packages/dify-plugin-async/src/dify_plugin_async/invoke_message.py)共用逐帧校验和关闭逻辑。模型钩子保留多模态内容、工具调用历史、计费文本及插件对数值类型错误与溢出的不同映射。
- [响应清理](../packages/dify-plugin-async/tests/test_http_message.py)在编码器、响应体和工作线程回调完成后再传递取消。新增的四组用例验证，清理期间的取消不会吞掉帧超限或编码器关闭错误。
  同步响应在专用线程完成读取和关闭后释放并发额度，不再排队等待默认线程池执行线程回收。专用线程可能稍后才退出。

最终 wheel 的 SHA-256 为 `e9580e2d6710466e6144f3946b624f529ead159dc21fe9c26ecb0dfd0000ce73`。
wheel、源码包和工作区中的 40 个 SDK 文件逐字节一致。
与本轮开始时相比，151 个包根导出及其公开方法共 435 项的签名、协程和异步生成器标记一致。
直接导入子模块辅助函数的调用方需检查 `session.blob_chunk_size` 的移除、`workers.loop_semaphore` 的参数变化和 `declarations.load_provider` 的返回值变化。

| 验证范围 | 结果 |
| --- | --- |
| 仓库与解释器 | `just check`、异步包 `ty check src`、同步测试 1,838 项通过。Python 3.12.13 与 3.13.15 各通过 857 项异步测试。3.12 的行覆盖率为 97.56%，分支覆盖率为 94.84%。 |
| [已发布 SDK 与 daemon](../packages/dify-plugin-async/tests/daemon/forward_test.go) | 以 `dify-plugin==0.11.1` 为对照，直接调用和 daemon 0.6.17 的 8 个插件包均通过 38 个动作的异常与正常请求。Tool、Model、Drive 的默认及镜像安装均通过。§11.13 所述的版本探测日志仍会出现。 |
| [Dify 1.20.0 与 daemon 0.6.15](../packages/dify-plugin-async/tests/dify/README.md) | 双租户隔离通过。12 次工作流执行含 8 次读写成功与 4 次预期的键缺失错误。草稿和发布后的 worker 各通过 4 个网盘场景，包括 7 MiB 文件的默认拒绝与启用分块后的逐字节校验。 |
| Dify 1.20.0 与 1.21.0 产品代码 | HTTP 二进制正文、中文路径与请求头、重复响应头和文件标记均通过往返检查。每版对 Tool、Agent 分别使用两种帧上限和五种文件长度，共完成 20 次严格分块合并。1.21.0 仅验证产品解析器。 |

单独运行异步包 `ty check tests` 仍有 §11.13 所述的 103 条诊断。
第 12 节的外部 TLS 发布条件仍需单独验收。

### 11.15 2026-12-14 类型、请求生命周期与插件接口重整

Dify 和 Plugin Daemon 的协议及调用行为是本轮兼容边界。
插件作者需要适配新的 Python 接口。
[正向模型](../packages/dify-plugin-async/src/dify_plugin_async/model.py)和[其他模型类型](../packages/dify-plugin-async/src/dify_plugin_async/model_modal.py)使用十种带 `slots` 的请求数据类，凭据和正文不会出现在它们自动生成的字符串表示中。
供应商通过 `def prepare_request` 处理参数，随后由 SDK 解析参数规则并在同一次调用中复用价格快照。
[反向 LLM](../packages/dify-plugin-async/src/dify_plugin_async/model_invocations.py) 和[反向 Tool](../packages/dify-plugin-async/src/dify_plugin_async/tool_invocations.py) 分别使用 `LLMInvocation` 和 `ToolInvocation`。
[网盘插件](../packages/dify-plugin-async/tests/plugin/drive/drive.py) 从 `self.runtime.credentials` 读取凭据，浏览和下载钩子接收已经校验的请求。

相对 §11.14 的工作区快照，异步 SDK 源码中的无参数 `dict` 标注从 290 处降到 0 处。
统计范围包括函数参数、返回值、带注解的变量及类型别名。
带 `slots` 的数据类从 13 个增至 35 个，直接继承 `TypedDict` 的声明从 2 个增至 13 个。
供应商凭据、参数和可扩展的 JSON 仍使用标明键值类型的映射。
源码 Python 文件共 11,009 行，比基线增加 631 行。
本轮只增加了开发依赖 Hypothesis，用于生成交错的工具调用片段。

[连接](../packages/dify-plugin-async/src/dify_plugin_async/plugin.py)每次启动时创建自己的任务组和活动请求表。
[会话](../packages/dify-plugin-async/src/dify_plugin_async/session.py)管理反向回包和连接共享的字节额度，[帧编码](../packages/dify-plugin-async/src/dify_plugin_async/frames.py)统一计算消息信封、十六进制和 base64 的预算。
[取消测试](../packages/dify-plugin-async/tests/test_runtime_output.py)覆盖启动中断、断管发生在响应清理前后、请求自取消，以及处理过子任务失败后再次取消。
测试分别验证了兄弟会话可以继续使用连接、断管清理受关停期限约束，以及终止帧顺序。

最终 wheel 的 SHA-256 为 `fc5882adce4ff296c00cbc3c25dd83f4a081ca284cc27e54babcb5204f08cd40`。
源码目录、wheel 和源码包内的 42 个 SDK 文件逐字节一致。

| 验证范围 | 实测结果 |
| --- | --- |
| 仓库与解释器 | `just check`、异步包 `ty check src`、同步测试 1,838 项通过。Python 3.12.13 和 3.13.15 各通过异步测试 949 项。3.12 行覆盖率 97.72%，分支覆盖率 95.08%。 |
| [0.11.1 与 daemon 0.6.17](../packages/dify-plugin-async/tests/acceptance/README.md) | 独立安装的 wheel 和 daemon 中安装的 8 个插件包均通过 38 个正向动作、40 组用例。每组先发送缺字段请求，再发送有效请求。Tool、Model、Drive 的默认和镜像安装全部通过。 |
| [Dify 1.20.0 和 daemon 0.6.15](../packages/dify-plugin-async/tests/dify/README.md) | 双租户 Tool 隔离通过。工作流 12 次调用与 0.11.1 及数据库记录一致，包括 8 次成功和 4 次预期的键缺失。Drive 的草稿与发布流程共 8 组场景通过，含 7 MiB 默认拒绝及启用分块后的逐字节校验。 |
| 1.20.0 和 1.21.0 的产品解析器 | 通过真实 SDK 和 daemon 0.6.17 的 Go 转换路径，用内存输入输出替代应用网络。每版通过 20 组普通及结构化反向请求、29 组正向消息与文件还原。覆盖空调用列表、非空引用、512 字节和 5 MiB 帧上限及双文件交错转发。1.21.0 的验证限于产品代码。 |

两个版本的 Dify 都要求助手历史的 `tool_calls` 是列表。
1.20.0 忽略 `opaque_body`，1.21.0 保留该字段。
正向模型请求接收 daemon 的 `tool_choice`，反向工具选择仍取决于 Dify 对该字段的处理。
自定义 Trigger 通过 `get_data()` 缓存整个迭代器正文时，压缩前也要满足帧预算。
大响应可以使用 `iter_encoded()` 增量压缩。

异步包独立环境运行 `ty check tests` 仍报告 91 条诊断，其中 69 条为依赖其他运行环境的导入。
其余诊断包括 Werkzeug 的同步响应类型、测试对 asyncio 私有传输对象的访问和刻意传入的非法参数。
[独立 TLS 验收](../packages/dify-plugin-async/tests/acceptance/tls_release.py)本轮仍是 20 项通过、9 项失败，涉及 CONNECT 后证书错误、握手取消和连接释放。
第 12 节记录相关发布条件。

### 11.16 2026-12-15 发布前验收

此次验证使用 `dify-plugin-async==0.12.0a1`，wheel 的 SHA-256 为 `fefaf574536572eb401b3e70e4a63f403886b4190509e6f54015846aace28a0d`。
核对了 15 个包含候选 wheel 的插件包，归档中 wheel 的字节均与独立构建一致。
[打包脚本](../packages/dify-plugin-async/tests/daemon/check.py)使用各自的 SDK 锁文件作为解析起点，避免对照插件在冷安装时临时选到镜像未提供的依赖。

| 检查范围 | 结果 |
| --- | --- |
| Linux，Python 3.12 和 3.13 | 每个版本通过同步 1,838 项和异步 1,022 项。3.12 异步行覆盖率 97.78%，分支覆盖率 95.03%。`just check`、两套构建及异步包 `ty check src` 通过。单独检查测试树还有 81 条类型诊断，含 53 条导入解析错误。 |
| [正向动作](../packages/dify-plugin-async/tests/acceptance/forward_actions.py) | 以 0.11.1 进程为基线，38 个动作共 40 组正常与异常请求。daemon 0.6.10、0.6.14、0.6.15、0.6.16、0.6.17 均通过 8 类插件包的动作对照，以及 Tool、Model、Drive 各两种安装路径。前四个版本还通过了对应发行镜像冷安装。§11.13 的旧包名探测日志仍会出现。 |
| TCP 调试 | 六类注册声明和资源与 0.11.1 逐帧比较。实际连接 daemon 0.6.15，验证握手、64 次并发回显和反向存储写入、读取。注册被明确拒绝时终止重连并隐藏密钥。调试应使用单独租户，以免断开时移除同名插件。 |
| [Serverless HTTP](../packages/dify-plugin-async/tests/test_serverless.py) | 在本地使用 daemon 0.6.17 的 Serverless 运行时客户端，通过 96 个正向请求。用该版本的反向写入器和受控存储应答验证 16 个并发 HTTP 事务。另测断连、分片、停读、关停和 Uvicorn 0.35.0 依赖下限。云端 builder、网关和生产部署仍待验证。 |
| Dify 解析 | 1.20.0、1.21.0 均通过 29 组正向与 20 组反向消息解析。产品 1.20.0、1.21.0 的反向多模态重排路由和语音识别的重复十六进制解码仍需产品侧确认。SDK 保持 0.11.1 的单次编码。 |
| [Dify 1.20.0 产品栈](../packages/dify-plugin-async/tests/dify/README.md) | 配套 daemon 0.6.15。跨租户存储隔离、工具反调 LongCat 流式和非流式、停止和断连通过。核对 12 次公开工作流及 PostgreSQL 节点记录，8 次成功各有 3 个节点，4 次预期的缺失键错误各有 2 个节点。网盘草稿和 worker 均验证了小文件、大文件、超限失败及分块重组。 |
| 模型与迁移 | 官方 LongCat、SearXNG 的原插件、0.11.1 和异步移植对照通过，签名智谱插件也通过基线验证。供应商使用本地受控响应。LongCat 计数时保留调用方模式，11 组样本与 0.11.1 一致。历史助手消息的 `function_call` 按完整字符串估算，GPT-2 样本由 16 修正为 26。 |
| [升级与回滚](../packages/dify-plugin-async/tests/dify/upgrade.md) | 同一插件从 0.11.1 升至 0.12.0a1，回滚到 0.11.1 后凭据和两次写入均可读取。回滚管理操作完成后有 16 次临时未就绪，22.164 秒后恢复。部署时需要以实际调用验证就绪。 |

[持续负载](../packages/dify-plugin-async/tests/dify/stop/load.py)使用 32 并发、7,680 个短会话和 1 个两秒长流，每个会话输出 5 个分片。
本轮采用的参考条件为吞吐量至少达到同步基线的 90%，首帧和完成时间的 P95 均不超过基线的 120%，消息完整、描述符不增长、异步进程在输入关闭后正常退出。
两版都收到了 38,405 个分片与 7,681 个结束帧。

| SDK | 请求/秒 | 首帧 P95 | 完成 P95 | 完成 P99 | RSS 变化 | 文件描述符 | 输入关闭 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 0.11.1 | 247.07 | 27.22 ms | 130.34 ms | 131.56 ms | +2,412 KiB | 5 → 5 | 观察器等候两秒后终止进程 |
| 0.12.0a1 | 244.44 | 26.81 ms | 131.52 ms | 137.79 ms | +4 KiB | 8 → 8 | 正常退出，退出码 0 |

该结果反映受控等待和交错输出场景。真实供应商延迟、长时间内存趋势和平台容量需要另行测量。
调用方应在会话内用 `async with` 消费反向流。已经读到一帧后暂停的独立消费者会保留未读尾部的额度，直至恢复或关闭迭代器。

**正式发布阻断项**仍为[独立 TLS 验收](../packages/dify-plugin-async/tests/acceptance/tls_release.py)。
锁定的 HTTPX2 / HTTPCore2 2.18.0 及隔离验证的 2.18.1 均为 20 项通过、9 项失败，涉及 1 项 CONNECT 证书错误后的连接池释放、6 项握手期间取消，以及 2 项公开调用的握手连接回收。
保留原验收条件，待正式依赖通过后复验。

### 11.17 2026-12-15 异步 SDK 覆盖率复核

Python 3.12 和 3.13 各通过 1,088 项异步测试，逐文件核对的未覆盖行和分支一致。
行覆盖率从 98.56% 提升到 99.18%（7,007/7,065），分支覆盖率从 97.10% 提升到 98.55%（1,900/1,928），两项门槛各为 95%。
两版均以发布的 `dify-plugin==0.11.1` 对照新 wheel，38 个正向动作的 40 组用例通过。
本次 wheel 的 SHA-256 为 `54f2424e1ed538832803bb3e021cbc67f6b3bc0694d7a0bb0b8a6b726e6c0abd`。

工具进程在成功路径上读完输出并正常退出，既能检查多余帧，也能让子进程写回覆盖率。
插件自取消后立即返回或抛出同名取消异常时，stdio 和 Serverless 都保留已发出的数据，随后发送一次错误帧和结束帧。
事件循环拒绝创建管道连接任务时，SDK 会关闭连接协程及复制的文件描述符。

唯一新增的 `# pragma: no branch` 位于 [Plugin.serve](../packages/dify-plugin-async/src/dify_plugin_async/plugin.py) 的最后一个模式分支。
[DifyPluginEnv](../packages/dify-plugin-async/src/dify_plugin_async/config.py) 将安装模式限定为三种，新增模式时应同步复核此处。
去掉标记并用同一份执行数据重算，分支覆盖率为 1,899/1,928（98.50%）。
剩余 58 行和 28 个分支保留在统计中，包括罕见的取消与资源回收路径、协议防御检查、可选插件能力和供应商输入变体。
优先为可复现的上游行为补测，避免为命中一行而伪造事件循环或解析器的内部状态。

## 12. 外部依赖、延期事项与后续完善

### 12.1 已确定的处理决定

12 月 2 日在三个 HTTPX2/HTTPCore2 版本上复跑了相同的 29 项 TLS 检查。
2.16.2、2.17.0 和上游 v2.17.1 标签的构建产物都通过 20 项，逐项对照为同样的 9 项失败。
12 月 3 日再以 PyPI 正式发行的 2.17.1 运行相同的 29 项检查，仍为 20 项通过、9 项失败。[TLS 检查](../packages/dify-plugin-async/tests/acceptance/tls_release.py)
12 月 5 日在 Python 3.12.13 和 3.13.15 上验证正式版 2.18.0，失败的仍是相同 9 项。
在 2.18.0 上合用两个上游补丁构建的实验版 HTTPCore2，在 Python 3.12、3.13 和 3.15 上均通过 29 项。
正式发布须等锁定的正式依赖通过同样的检查。[HTTPX2 2.18.0](https://github.com/pydantic/httpx2/releases/tag/v2.18.0) · [TLS 验收脚本](../packages/dify-plugin-async/tests/acceptance/tls_release.py)

| 事项 | 已确认状态 | 本次处理 |
| --- | --- | --- |
| CONNECT 后 TLS 失败占用池容量 | 12 月 5 日 PR 仍开放。单用该补丁恢复 4 项代理场景，合计 24/29。[HTTPX2 #1226](https://github.com/pydantic/httpx2/pull/1226) | SDK 使用公开关闭接口，以正式依赖的 TLS 检查为发布条件。 |
| AnyIO TLS 握手取消后的 stream 清理 | 12 月 5 日 PR 仍开放。单用该补丁恢复 5 项直连与 SDK 场景，合计 25/29。[HTTPX2 #1335](https://github.com/pydantic/httpx2/pull/1335) | 发布检查同时覆盖直接连接、代理 TLS 和重复取消。 |
| 依赖版本 | 异步包使用 HTTPX2/HTTPCore2 2.18.0、idna 3.21 和开发依赖 cryptography 51.0.1，构建后端下限为 uv_build 0.13.13。[HTTPX2](https://pypi.org/project/httpx2/2.18.0/) · [HTTPCore2](https://pypi.org/project/httpcore2/2.18.0/) | 此前核验了 37 个 PyPI 包的 823 个发行文件。§11.15 增加 Hypothesis 6.173.3 和传递依赖 sortedcontainers 2.4.0，当前锁文件共包含 39 个 PyPI 包。 |
| 重定向 Cookie | 响应 URL 的目录超过 1,024 字节时，HTTPX2 会跳过 Cookie 写入。[上游说明](https://github.com/pydantic/httpx2/releases/tag/v2.17.0) | 接受上游的长度限制。常规测试覆盖普通路径和带长查询参数的重定向。[回归用例](../packages/dify-plugin-async/tests/acceptance/test_redirect_cookie.py) |
| 模型调用参数 | LongCat 声明 `temperature` 最大为 1。Dify 1.20.0 经 daemon 0.6.16 调用异步插件时，受控供应商实收 `3` 和未声明的嵌套选项。供应商可以接受这次调用，也可以拒绝。 | 取值范围和扩展选项由供应商校验。模型适配器按供应商协议编码请求。HTTP 400、HTTP 200 错误正文和已输出部分文本后的流内错误，都能把供应商的原因带回 Dify 模型客户端。[stdio 回归](../packages/dify-plugin-async/tests/test_model_protocol.py) · [产品验收](../packages/dify-plugin-async/tests/dify/longcat.py) |
| Tool 运行时的凭据类型 | 发布版向插件提供枚举，官方工具中有 21 处枚举成员比较。 | 异步插件从 `dify_plugin_async` 导入 `CredentialType`。三个成员 `API_KEY`、`OAUTH` 和 `UNAUTHORIZED` 的协议值分别为 `api-key`、`oauth2` 和 `unauthorized`，通过 `.value` 可取到原字符串。[Tool 回归](../packages/dify-plugin-async/tests/test_tool_actions.py) |
| 模型结果中的 `system_fingerprint` | 同一端点返回指纹时，0.11.1 的通用 OpenAI 适配器在 SDK 帧中写入 `null`，Dify 1.20.0 经 daemon 0.6.16 读到空字符串。异步适配器的非流结果和流式末块均保留供应商原值。供应商省略指纹时，两套安装的产品客户端均读到空字符串。 | 透传供应商提供的指纹。插件通过 Session 反向调用模型并合并为非流式结果时，普通及结构化输出都保留收到的最后一个非空指纹，全程缺失则保持 `None`。[供应商到 SDK](../packages/dify-plugin-async/tests/test_http_calls.py) · [反向调用对照](../packages/dify-plugin-async/tests/test_reverse_contract.py) |
| 响应关闭重试 | 2.17.0 已包含 #1353。首次关闭抛错或被取消时，流式响应上下文可以再次关闭连接，服务端收到 EOF，同池下一次请求成功。[上游 PR](https://github.com/pydantic/httpx2/pull/1353) | 单独运行 `just test -q packages/dify-plugin-async/tests/acceptance/test_response_close.py`，2.16.2 两项均失败，2.17.0 和 v2.17.1 构建的 wheel 两项均通过。 |
| daemon 依赖文件选择 | #860 仍开放。0.6.16 在无锁的同一测试包上，默认安装实际导入 2.0.0，配置镜像则导入 requirements 固定的 1.0.0。[daemon issue](https://github.com/langgenius/dify-plugin-daemon/issues/860) · [0.6.16 安装器](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.16/internal/core/local_runtime/setup_python_environment.go) | 新包继续提供一致的声明、有效锁与导出的 requirements。 |

三个原配 daemon 在 `pyproject.toml` 和 `requirements.txt` 同时存在时，默认选 pyproject，配置镜像则优先读 requirements，这个选择发生在检查锁之前。
只有 requirements 时两条路径都读它。选中 pyproject 后，有锁且未设忽略才加 `--frozen`，否则执行普通 sync。[安装器的选择顺序](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.15/internal/core/local_runtime/setup_python_environment.go)
本次没有要求旧 daemon 改变这一选择规则，包内材料和目标环境的安装结果仍需按第 9 节验收。
SDK 实现可以与上游修复并行推进。若锁定版本在支持的 TLS 路径不能满足资源回收验收，则延后该候选的正式发布。

### 12.2 本地取消后立即关闭反向调用（已采用方案 A）

异步运行时接受 `Plugin.cancel(session_id)`、反向回包缓冲溢出或输入 EOF 时，保存首次取消原因并立即关闭相应的 Session。
已经等待回包的调用被唤醒，随后发起的 Session 调用在插件进程内失败。
插件仍可在 `finally` 关闭文件、HTTP 响应，或直接向供应商释放资源。
输出通道可写时，只发送一次 `error(CancelledError) → end`。插件捕获取消后返回或继续产出业务值，都以第一次接受的取消结束。清理抛出的普通异常只在运行日志中记录会话 ID 和异常类型。[运行时](../packages/dify-plugin-async/src/dify_plugin_async/plugin.py)

**产品停止与插件取消的时序**

Dify 1.20.0 的 Chat 消费循环要等下一块模型输出，才有机会在发布时检查停止标记。用产品代码、独立 Redis 和受控 HTTP 流验证，写入标记后静默 350 ms，线程与连接仍在，放出下一块才观察到停止和 HTTP 连接关闭。
Workflow 会阻止新就绪的节点入队，执行中的节点可以收尾。§11.6 的公开 API 实测中，主动停止与仅断开 SSE 产生了不同的落库终态。[Chat 消费循环](https://github.com/langgenius/dify/blob/1.20.0/api/core/app/apps/base_app_runner.py#L298-L352) · [Workflow 停止策略](https://github.com/langgenius/dify/pull/41090)

已核对的 daemon 0.6.10、0.6.14、0.6.15 和 0.6.16 全双工协议只向 SDK 发送 `request` 和 `backwards_response`。
普通调用的父请求取消，或 daemon 收到第一条有效的终止 `error`、`end` 时，会关闭响应流、移除该会话的监听。stdio 进程和其他会话仍可继续运行，因此插件无法用管道是否可写判断本次调用能否收到回执。
用 0.6.16 的会话、调用分发和本地运行时连接真实 HTTP 客户端与 Python 子进程。A、B 共用一个进程，关闭 A 的 HTTP 响应后，向 A 写回执得到 `ErrSessionNotFound`，B 仍收到回执并正常结束。子进程的 stdin 只收到 A、B 的两条请求和 B 的回包。[stdio 路由的建立与释放](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.16/internal/core/local_runtime/io.go#L35-L96)
daemon 先按租户、插件和键执行 `storage.delete`，再发送确认。
在这两步之间失去回包，删除结果只能记为未确认。若新请求已复用同一键，自动重试可能删掉新请求的值。
Endpoint 从 0.6.14 起会在 HTTP 客户端断开后保留会话至完成或自身截止时间，serverless 的反向请求则另走 HTTP transaction。[输入协议](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.16/internal/core/session_manager/session.go#L285-L290) · [终止与移除监听](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.16/internal/core/io_tunnel/generic.go#L137-L189) · [存储删除与确认](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.16/internal/core/io_tunnel/backwards_invocation/task.go#L614-L624) · [Endpoint 断连处理](https://github.com/langgenius/dify-plugin-daemon/blob/0.6.16/internal/service/endpoint.go#L241-L249)

**SDK 与插件的实际行为**

修复前，`finally` 可在本地取消后新发 `storage.delete`，无回包时 `TimeoutError` 会覆盖取消原因。将单次回包超时设为 160 ms 后，两个清理操作各约 100 ms 成功，累计约 201 ms。
插件捕获取消后继续产出业务值时，调用方还可能收到 `stream → end`。
方案 A 在 SDK 接受取消时关闭会话，正常调用仍使用原来的回包超时。[Session 等待逻辑](../packages/dify-plugin-async/src/dify_plugin_async/session.py) · [同步版输入协议](https://github.com/langgenius/dify-plugin-sdks/blob/v0.11.1/src/dify_plugin/core/entities/plugin/io.py#L10-L16)

扫描官方插件快照 `008c7891` 中六类插件的 2,598 个生产 Python 文件，50 个文件中共 63 处显式 `finally`，逐处核对未发现直接调用 Dify Session 的实例。这一观察限于公开源码中的显式调用。
通义 Qwen-Long 在收尾时通过供应商客户端删除上传的文件。企业微信插件确实使用 Dify storage 保存处理中标记，在后续轮询拿到完整结果时删除。[通义文件清理](https://github.com/langgenius/dify-official-plugins/blob/008c7891b6a33e453a5ba53df5157d38825e2c07/models/tongyi/models/llm/qwen_long.py#L90-L115) · [企微轮询](https://github.com/langgenius/dify-official-plugins/blob/008c7891b6a33e453a5ba53df5157d38825e2c07/extensions/wecom_bot/endpoints/wecom_message.py#L241-L265)

**方案 A 的验收**

用 daemon 0.6.16 默认安装器安装含候选 wheel 的 Tool，独立插件进程执行普通并发调用、取消期间的 storage 清理和捕获取消后继续产出三组场景。
daemon 在被取消的会话只收到首次取消的 `error` 和 `end`，另一会话正常收到结果。向旧请求补交迟到回包后没有额外输出。[stdio 回归](../packages/dify-plugin-async/tests/test_stdio.py) · [清理与输出回归](../packages/dify-plugin-async/tests/test_connection.py)
同进程自取消也覆盖了输出管道被并行请求占用的情况。已写入管道的首块可以排空，后续业务值被丢弃，终止帧按顺序送达。
私有插件若在退出时依赖 Dify 删除临时状态，需要由状态所有者安排回收。Python 任务的本地清理遵循协作取消语义。[Python 任务取消](https://docs.python.org/3.12/library/asyncio-task.html#task-cancellation)
产品点击停止后向特定插件请求传递取消信号的协议见 §8.2 和 §8.3。

### 12.3 后续阶段的交付事项

以下工作完善方案的可执行细节，不改变第 1 节的目标与边界。

| 待确认项 | 需要形成的结果 |
| --- | --- |
| 分发与版本 | 确认独立发行及导入名称、可用发布权限、候选版本与同步发行线的维护安排。 |
| 兼容基线 | 保留四个 daemon 版本的正向协议与冷安装对照，以及 §11.7 的 0.6.16 回退记录。候选发布时复核新增目标版本。 |
| 网盘文件 | 复核将来发布的 Pipeline 是否恢复旧版本丢失的凭据选择，并在采用 OAuth 刷新的真实网盘验证能力配置持久化。定制帧上限以实际部署另验。 |
| 公共接口 | 固定每类 hook、Protocol、Session 方法、File 读取和流关闭的签名，提供可运行的迁移示例。 |
| 容量与时间 | stdio 已实测活动请求 512 MiB、输入单帧 128 MiB 及反向应答的独立容量。其余传输在各自的并发负载下确定容量、超时和清理预算。 |
| 平台与 serverless | 确认承诺支持的平台、真实 builder 和启动配置，固定验证环境与可回退的镜像身份。 |
| 性能门槛 | §11.16 记录本地对照及参考条件。目标环境仍需确认长时间负载、事件循环延迟和资源增长的门槛。 |
| 可选 daemon 增强 | 如纳入交付，单独固定取消能力的协商位置、两个方向的生命周期和兼容验证；基础版本仍须独立通过。 |

后续阶段按第 10 节推进，并在第 11 节记录每次实测所用的版本、覆盖范围和验收结果。
最终发布依据真实 SDK 进程、最终插件包、完整产品组合和持续负载的验收结果。
