# AGENTS.md — BST Inspection 多语言项目

## 多语言文本同步规则

当任意一种语言的页面文件内容被修改时：
1. 立即在全部 7 个语言目录中找到对应的文件
2. 在提交前，将同一语义变更**同步应用到所有**语言版本
3. 英文版本（`docs/*.md`）作为内容结构的权威参考；中文版本作为文风权威参考

### 文件映射对照表

| 英文（根目录） | 中文 | 法语 | 俄语 | 西班牙语 | 葡萄牙语 | 阿拉伯语 |
|----------------|---------|--------|---------|---------|------------|--------|
| `docs/about.md` | `docs/zh/about.md` | `docs/fr/about.md` | `docs/ru/about.md` | `docs/es/about.md` | `docs/pt-BR/about.md` | `docs/ar/about.md` |
| `docs/services.md` | ... | ... | ... | ... | ... | ... |
| 所有 .md 页面同理 | | | | | | |

### i18n 数据同步

`docs/_data/i18n.yml` — 全部 7 种语言共用此单一文件。
- 在一个语言分区新增/修改 key 时，须**同时在全部 7 种语言**中操作
- 每个语言分区必须拥有完全相同的 key 集合

### 提交前检查

在执行 `git commit` 之前：
1. 运行：`for lang in zh fr ru es pt-BR ar; do diff -q docs/about.md docs/$lang/about.md; done`
2. 若有页面文件在某语言中被修改但其他语言未修改 → 自动生成缺失的翻译
3. 若差异仅为结构性的（frontmatter/lang 字段）且所有内容一致 → 可以跳过

## AI 搜索与 Agent 机器层维护规则

### 人读界面零改动

- 机器层改动不得修改任何页面的可见文案、结构、导航、页脚、样式、图片、现有 URL 与 `#fa`…`#ta` 锚点，也不新增可见 FAQ 或面向访客的页面。
- 页面正文、frontmatter、`docs/_data/i18n.yml`、`header.html`、`footer.html`、`hero.html`、`page.html`、`default.html`、CSS/JS/字体/图片、404 页面与 `robots.txt` 保持原样；机器层只动不可见元数据、JSON-LD、机器端点、数据文件和下载资源。
- `robots.txt` 保持 `Allow: /` 全量放行；机器端点以英文为规范版本，frontmatter 标 `sitemap: false`，不进导航或 sitemap。

### 事实源与同步

- **`docs/_data/company.yml`**：价格、联系方式、覆盖国家（中国、越南、印度、孟加拉国、泰国、马来西亚、柬埔寨、斯里兰卡固定顺序）、8 项服务名称/锚点/阶段/预约窗口、时效、询盘字段与页面路径的唯一事实源；改事实时同步更新 `facts_updated`，并同步全部 7 种语言可见页面和机器输出。
- **`docs/_data/answers.yml`**：买家问答，每条必须有 `source_url` 与 `source_anchor`，答案不得超出所引页面；不因机器层新增可见 FAQ，也不输出 `FAQPage`。
- **`docs/_data/content_dates.yml`**：按 URL 记录最后实质内容修改日期（从 git 历史回填）；改页面正文时更新对应日期，不改页面 frontmatter，不添加可见日期。
- **`docs/_includes/schema.html`**：由 `head.html` 在非 404 页面引入，每页输出单个 JSON-LD `@graph`（组织、WebSite、页面、面包屑、服务 ItemList、价格 OfferCatalog、文章 Article）；不要在 `head.html` 或 `post.html` 恢复分散的 JSON-LD。
- **`docs/llms.txt` 与 `docs/data/`**：`llms.txt`、`company.json`、`answers.json`、`content-index.json`、`quote-request.txt`；`content-index.json` 自动遍历现有页面与文章，不得把 404 或机器端点收进去。
- **订单流程页**：不再提供预订表格下载；7 种语言的 `order-procedure.md` 第一步均引导客户直接发送邮件至 `jeffrey@bstinspection.com`，说明产品及类别、订单数量、工厂所在地、目标验货日期和所需服务。不要恢复 `docs/BST booking form.doc` 或 `/BST booking form.doc` 链接。
- 不写没有事实依据的字段：无已核实官方主页不写 `sameAs`，无确认具名作者不写 `Person`，不编造评分、评论、案例或可下载报告样本。

### 提交前回归

改动机器层、数据或模板后，先构建再运行校验脚本（Python 3.10+，需安装 PyYAML）：

```bash
bundle exec jekyll build --source docs --destination docs/_site
python scripts/validate-ai-surface.py docs/_site
```

- 发布前或涉及 `head.html`、`post.html`、其他模板或静态资源时，用 `--baseline <改动前构建目录>` 对比可见 DOM/文本、静态资源哈希、HTML 页面集合与 sitemap URL 集合。
- 本地验证过 HTTP 后，可加 `--http-base http://127.0.0.1:4000` 对代表性爬虫 UA（GPTBot、OAI-SearchBot、PerplexityBot、ClaudeBot、Google-Extended 等）检查核心页面与端点返回 200。
- 校验失败先修复构建或数据，不要通过改页面正文、放宽断言或新增可见内容来绕开。

## 文风与 SKILL 使用规则

### humanizer-zh（去 AI 味）— 善用、多用

- **加载方式**：本规则**引用（不复制）**外部 skill：`C:\Users\AFewMoon\Documents\Projects\SKILLS\humanizer-zh`
  - 需对文本做去 AI 味处理时，读取该目录下的 `SKILL.md` 与 `README.md` 并遵循其方法（24 种 AI 写作模式的识别与重写）
  - 不以任何形式将 SKILL.md/README.md 的内容复制进本仓库，保持外部单一事实来源
- 中文文档必须应用去 AI 味处理，但**适当保持商业宣传的书面冗余表达，不要过分口语化**
- 外文文档亦可参考该 SKILL
- 英文文档（`docs/*.md`）虽是内容结构的权威基准，但**中文文档是文风基准**
- 本项目是商业宣传站点：借鉴该 skill 去 AI 味的纪律，但保持商业宣传风格，不得极端口语化成"贴吧体"

### official-document-skill（公文）— 慎用、批判性使用

- 本项目是商业宣传站点，不是公文场景
- 如使用该 SKILL，仅借鉴其正式、克制的行文纪律，必须保持商业宣传的特征，不得沾染公文腔

## 网络 / Git 代理

- 远端仓库：`https://github.com/bstinspection/bstinspection.github.io.git`
- 推送前先确保无代理直连；若直连失败，再配置 7890 端口代理重试：
  ```bash
  # 先确保无代理，直接推送
  git config --local --unset http.proxy
  git config --local --unset https.proxy
  git push
  ```
  - 若直连失败，配置代理后重试：
  ```bash
  git config --local http.proxy http://localhost:7890
  git config --local https.proxy http://localhost:7890
  git push
  ```
  - **若两者皆失败：立即停止，不再重试其他方式。** 先清除代理配置：
  ```bash
  git config --local --unset http.proxy
  git config --local --unset https.proxy
  ```
  - 随后**如实向用户报告失败**：说明直连与代理均未成功、附上错误输出、注明代理配置已还原，交由用户决定下一步
- 推送成功或确认失败还原配置后，均不再残留代理配置

## 域名 / 基础设施管理

- **域名注册商**：[NameSilo](https://www.namesilo.com) — 域名 DNS、续费、解析等在此管理
  - 操作域名相关变更（如修改 DNS 记录、更换解析服务、续费）须登录 NameSilo 控制台
  - 本仓库（GitHub Pages）仅承载站点静态内容，不涉及域名注册/解析管理

## 架构参考

- **引擎**：Jekyll 静态站点（GitHub Pages）
- **语言**：en ✅ zh ✅ fr ✅ ru ✅ es ✅ pt-BR ✅ ar ✅
- **持久化 i18n 数据**：`docs/_data/i18n.yml`
- **机器事实源**：`docs/_data/company.yml`、`answers.yml`、`content_dates.yml`；结构化数据在 `docs/_includes/schema.html`，机器端点为 `docs/llms.txt` 与 `docs/data/*`
- **机器层校验**：`python scripts/validate-ai-surface.py <构建目录>`（详见上文“AI 搜索与 Agent 机器层维护规则”）
- **语言子目录**：`docs/zh/` `docs/fr/` `docs/ru/` `docs/es/` `docs/pt-BR/` `docs/ar/`
- **链接的语言前缀**：在模板中使用 Liquid 变量 `{{ lang_prefix }}`
- **当前页面的基础路径**：在模板中使用 `{{ base_path }}`（用于语言切换器链接）
- **语言路由映射**：
  - 英语 → `/`
  - 中文 → `/zh/`
  - 法语 → `/fr/`
  - 俄语 → `/ru/`
  - 西班牙语 → `/es/`
  - 葡萄牙语/巴西 → `/pt-BR/`
  - 阿拉伯语 → `/ar/`
