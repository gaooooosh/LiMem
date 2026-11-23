# Workflow1 显式记忆抽取

默认模型为 Qwen3-1.7B，准入模型为独立的 BERT v4。

## 输入、输出与处理

输入为完整车辆 Session。程序按原始 `records` 数组决定抽取路径，Session 边界 Record 也计入原始条数。超过 10 条进入动作分轮，10 条及以下使用原有 v5 抽取路径。两条路径将输出合并到原 Session 一次写入。

### 长 Session

~~~mermaid
flowchart LR
    S[完整 Session] --> A[按动作划分原始 Record]
    A --> E[逐轮还原完整 Record 并预处理]
    E --> X[逐轮显式抽取]
    S --> P[前文查询用的原始 Record]
    X --> Q[缺少对象或原值时查询前文]
    P --> Q
    Q --> M[合并各轮并补充明确的人物澄清]
    M --> W[校验必保动作并写入完整 Session]
~~~

分轮模块用请求、进展和结果判断动作边界。同一条 Record 可以支持多项动作，各轮保留原编号及前轮编号。每轮重新从原始记录构造差分视图。抽取已有主张缺少被指代的对象时，程序沿前轮编号查找当时已经出现的来源，也可以查阅此前未分轮的 Record。查到的原文加入该条记忆的 Evidence。确认取消结果时保留能够对应的取消指令。当前 Session 后文明确澄清先前人物称呼时，写入前补全姓名并保留两处来源。

同一个 Session 的各轮输出合并后，使用完整 Episode 核对必保动作。程序再结合当前记忆库中的历史处理已经核实的人物或地点引用，统一写入 MemoryItem、Evidence 和 Entity。长 Session 的运行记录位于 `debug/workflow1-v5/<运行编号>/`，可查看 `rounds.json`、各轮的草稿与 `source-decisions.json`。

### 10 条及以下的 Session

写入入口将原始 Session、完整 Episode、差分主张视图和稳定用户引用传给 v5 抽取器。

```mermaid
flowchart TD
    S[完整Session] --> P[RawDataParser]
    P --> E[EpisodeBuilder + 状态池主张视图]
    E --> G{G：是否存在Required Action}
    G -->|有| GS[程序表达有明确来源的设置动作；Qwen补充其余主张]
    G -->|无| GF[Qwen自由生成主张和来源索引]
    GS --> V[来源、顺序、重复及必保覆盖校验]
    GF --> V
    V --> T[T：只为现有空target重构目标]
    T --> C[C：逐个判断target类型]
    C --> N[组装完整context；N筛选其他实体提及]
    N --> B{是否存在Required Action}
    B -->|有| I[I：协议字段及身份边界]
    B -->|无| BA[B：CPU BERT判定；阈值0.5]
    BA -->|保留| I
    BA -->|清空| Z[items为空]
    Z --> I
    I --> F[再次校验必保覆盖]
    F --> L[L2Result]
    L --> R[依据当前来源和历史关系解析人物]
    R --> W[MemoryStore写入及embedding]
```

G输出开放主张，不输出持久化Entity ID。程序校验来源并拼接Evidence.context；MemoryStore继续完成实体绑定。单次已完成行为的环境不自动变成condition。B只保留或清空整份候选，不修复参数；I不代替模型事实判断。

人物解析使用本次请求来源上的联系人筛选、拨号姓名或联系人预览。已确认的历史 Person 使用同一 Entity 和姓名。两个称呼经本次预览确认属于同一个新对象时，合并为一个本次 Episode 的实名 Person。共用昵称缺少区分信息时保留原称呼，在 Entity 名称标明身份未确认。已通过来源识别号确认的操作者在主张开头使用姓名。像“副驾温区”这样的动作对象保持原文。历史关系推理沿用 v5 的联系人解析。

调用、JSON、来源或必保覆盖失败时结束并保留错误；没有自动重试、输出修补或模型回退。合法输出仍可能存在行为性质、参数归属或语义错误，结构校验不代表内容完全正确。

## Python调用

```python
from pathlib import Path
from limem.llm_client import QwenLLMClient
from limem.memory_item_extractor.factory import create_workflow1_extractor

extractor = create_workflow1_extractor(
    QwenLLMClient(), trace_root=Path("var/debug/workflow1-v5")
)
result = extractor.extract(
    episode, claim_episode=claim_episode,
    user_ref=raw_session["user_id"], raw_session=raw_session,
)
```

上述代码得到抽取结果。完整人物解析和写入通过 HTTP Session 写入入口执行。该入口从当前记忆库读取历史，再调用人物解析和 MemoryStore。`config/llm.toml` 及 DeepSeek、Ollama、SGLang、vLLM 模板继续用于巩固等既有功能。

## 模型资产

Git只提供框架，不提供Qwen和BERT权重，不包含训练集、142/300评测集、API记录或运行时密钥。

部署需要两份已有模型资产：

1. Qwen3-1.7B完整模型目录。默认放在`llm/Qwen3`，也可用`LIMEM_MODEL_PATH`指定其他目录。
2. 已训练的BERT v4完整目录，放在`llm/bert-behavior-admission-v4`。其文件、字节数和SHA256见[bert-assets.json](bert-assets.json)。本仓库尚未发布该模型的公开下载地址，需从本次LiMem研发资产取得，不能用通用预训练BERT替代。缺失时直接失败。

LiMem默认安装CPU torch 2.6.0及transformers 4.49.0。BERT设置4个CPU线程、0.5阈值，单Record超过512 token报错，不截断、不联网下载。Qwen使用单独的Linux/WSL Python 3.12环境；原验证环境为vLLM 0.10.2、transformers 4.55.2。

```bash
# 在Linux/WSL创建独立的Qwen环境，安装GPU推理依赖。
python3.12 -m venv "$HOME/.venvs/limem-qwen"
"$HOME/.venvs/limem-qwen/bin/python" -m pip install -r scripts/requirements-qwen.txt

# 启动；脚本不会安装或下载权重。
LIMEM_MODEL_PATH=/path/to/Qwen3-1.7B bash scripts/serve_qwen_wsl.sh

# 在LiMem环境中安装并启动服务；云端/embedding凭据按根README填写。
uv sync --locked
uv run python -m limem.service.main
```

Qwen服务名为`qwen`。`config/qwen.toml`固定温度0、seed0、4096输出上限、120秒超时；上下文16384。调用关闭思考模式，使用严格JSON Schema，T使用原256输出上限。服务脚本选择guidance、紧凑JSON且禁止grammar fallback。CPU BERT环境与GPU vLLM环境保持独立。

Docker会只读挂载BERT目录。模型在宿主机时，将`config/qwen.toml`的base_url改为`http://host.docker.internal:8001/v1`，并让Qwen监听容器可达的地址。不要把权重复制进镜像或Git。

## 测试与范围

```bash
uv sync --locked
uv run pytest -q
```

提交内测试使用合成样例核对严格 JSON、模型参数、目标重构与来源保留。分轮测试核对 10 条和 11 条边界、共享 Record、前文时间范围和人物澄清。HTTP 测试用固定模型响应执行真实写入，检查原始 Session 完整保存、分轮 Evidence 保留原编号，以及再次提交同一 Session 时返回重复错误。

长 Session 接入时，通过 HTTP 写入入口使用真实的本地 Qwen3-1.7B 和 BERT v4 重跑 Mixed v10 的 12 条开发评测 Session。12 条全部写入成功，44 个动作轮次的 Record 成员与接入前一致。核对原始 Session 和来源编号，覆盖前轮媒体名、对应的取消指令和后续人物澄清。历史 v4 迁移记录见 [MERGE-VALIDATION.md](MERGE-VALIDATION.md)。
