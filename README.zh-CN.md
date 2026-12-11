# boostplugins

**模型无关、推理期的能力插件,适配任何 OpenAI 兼容的 LLM。**

[English](README.md) · 简体中文

`boostplugins` 在**回答时**多花一点算力,去做小本地模型不擅长的事——算术、能真正跑起来的代码、以及老老实实遵守格式要求——**完全不改模型**。它是推理期的「外挂」,不是微调:不训练、不动权重、不加适配器。纯 Python 标准库,零必需依赖。

它最初是 [NestGate](https://github.com/InnoNestX/NestGate) 里的 "Boost" 代理,现在抽成一个独立小库发布,方便任何人把它架在自己的模型前面。

## 三个能力

| 能力 | 做什么 |
|---|---|
| **math** | 模型写一段 Python 程序算出答案并打印;沙箱运行它;模型再根据打印结果作答(程序辅助推理 / PAL)。 |
| **code** | 生成多个候选解;每个都跑一遍「题面自带的例子」**和**「模型另写的测试」;留下证据最支持的那个(双执行一致性,CodeT 式);失败的用例带着真实报错回炉修复。 |
| **check** | 找出请求里可验证的约束(长度、大小写、标点、JSON、列表、结尾、关键词规则……);用代码检查草稿;把违规项送回模型修正。 |

外加代理里的通用策略:`auto`(按请求自动路由)、`cot`、`sc<N>`(自洽)、`verify`(草稿 → 自检 → 终稿)、`think`(打开模型原生思考模式)。

## 到底有没有用?

在**单个**模型上实测——`gemma-4-e4b` 级别、4bit MLX、LM Studio、Apple Silicon。配对运行,plain 与 boost 用同一批题。**不同模型/基准结果会不同**,请把下表理解为「这套外挂对一个小本地模型做到了什么」,而不是普适结论。

| 能力 | 基准 | plain | boost | 差 |
|---|---|---:|---:|---:|
| code | HumanEval+ (164) | 79.3% | 86.6% `@code` | **+7.3pp** |
| code | MBPP+ (377) | 67.9% | 74.8% `@code-quick` | **+6.9pp** |
| code | LiveCodeBench (175) | 36.0% | 35.4% | ~持平 |
| check | IFEval 提示级 (120) | 80.0% | 86.7% `@check` | **+6.7pp** |
| check | IFEval 指令级 | 85.3% | 89.5% | **+4.2pp** |
| math | MATH500 (200) | 26.5% | 33.5–36.5% `@math` | **+7–10pp** |
| math | GSM8K (200) | 92.5% | 92.5% | 已饱和 |

诚实说明:

- **code** 增益最稳(HumanEval+/MBPP+ 在 McNemar 配对检验下显著)。更难的竞赛题(LiveCodeBench)没涨——外挂主要是修好了被截断的输出,没抬高通过率。
- **check** 是单次配对运行(尚未做显著性检验)。
- **math** 增益真实但 **n=200 下尚不显著**(两次 `@math` 分别 33.5% 和 36.5%,plain 26.5%)。GSM8K 本就饱和,外挂无从发力。
- 自洽(`sc5`)和一个「扩展约束」变体也试过,对这个模型**净收益为零**,所以默认不开启。我们只报实测到的。

完整方法学、跑间噪声、逐题失败归因,以及所有**没有**帮上忙的尝试,见 **[BENCHMARKS.md](BENCHMARKS.md)**。

## 安装

```bash
pip install boostplugins
```

需要 Python 3.10+,无依赖。(`code`/`math` 沙箱在 macOS 上最强,见 [SECURITY.md](SECURITY.md)。)

## 两种用法

### 1)当即插代理(任意 OpenAI 客户端)

先在 `:1234` 起一个本地 OpenAI 兼容服务(LM Studio、vLLM、llama.cpp server……),然后:

```bash
boostplugins          # 监听 127.0.0.1:1235,上游 http://127.0.0.1:1234
```

把任意 OpenAI 客户端指向代理,在模型名后加 `@<策略>`:

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:1235/v1", api_key="not-needed")
r = client.chat.completions.create(
    model="your-local-model@auto",
    messages=[{"role": "user", "content": "写一个 Python 函数 is_prime(n),再写 3 个测试。"}],
)
print(r.choices[0].message.content)
```

用环境变量配置:`BOOST_HOST`(绑定地址,默认 `127.0.0.1`;容器里设 `0.0.0.0` 对外暴露)、`BOOST_PORT`、`LMS_URL`、`BOOST_STRATEGIES`、`BOOST_PARALLEL`。`boostplugins --help` 看详情。

### 2)当库(用你自己的模型调某个能力)

```python
import boostplugins

# `complete(body, messages, **over) -> (text, usage)` 封装你的模型。
text, usage = boostplugins.plugin_math(complete, body, msgs, fallback)

# route() 为请求挑能力:
boostplugins.route("3 个苹果 1.2 元,7 个多少钱?")  # -> "math"
```

可运行的 `complete` 示例(接任意 OpenAI 兼容端点)见 [`examples/`](examples/)。

## 结构(以及如何扩展)

```
boostplugins/
  _core.py                 经过验证的引擎(沙箱 + 全部能力逻辑)
  proxy.py                 OpenAI 兼容代理 + `boostplugins` 命令
  capabilities/
    math.py  code.py  check.py   一能力一路径,各自暴露 NAME、SUMMARY、run
```

所有能力共用同一个经过审计的沙箱,各占一条 import 路径。要加新能力:在 `capabilities/` 放一个暴露 `NAME`、`SUMMARY`、`run(...)` 的模块,再在 `capabilities/__init__.py` 里注册。

## 安全

`math` 和 `code` 会在沙箱里运行模型写的 Python。**请读 [SECURITY.md](SECURITY.md)**——OS 级隔离仅限 macOS;在 Linux/Windows 上靠的是静态白名单 + 资源限制,所以不可信的模型输出请放进容器里跑。

## 许可与署名

Apache-2.0。由 **XuXuClassMate** 与 Claude 一起构建。源自 NestGate 的 Boost 代理。欢迎贡献——GitHub 上提 issue 和 PR。
