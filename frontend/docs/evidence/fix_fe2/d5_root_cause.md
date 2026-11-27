# D5 根因取证结论 —— 技能页面粘贴文本被裁剪（t_d4ee986e / FIX-FE2）

日期：2026-11-27（UTC） · 基线：frontend main `25b96e8` · 部署基线 `5dcdce2`（两者该视图同构）
取证方式：静态全量扫描 + 真实浏览器复现（Chrome via CDP，MSW 模式 dev server，逐字镜像后端契约）

## 结论（一句话）

**SKILL.md / 附属脚本编辑器本身不裁剪**（60K 粘贴即时与保存后均完整）；
人类看到的「粘贴被裁剪」发生在 **带原生 maxlength 且无字数计数器的 el-input 字段**
（changelog 2048 / description 1024 / display_name 128 / slug 64）——
超限时浏览器原生 maxlength **静默裁剪、零反馈**；且 changelog/description 前端上限
**宽于后端**（2048>2000、1024>1000），夹缝文本提交即 422。

## 复现证据（真实浏览器，Input.insertText 真实输入管线）

| # | 操作 | 即时结果 | 保存后结果 |
|---|------|----------|-----------|
| A | skill_md 粘贴 60,032 字符 | textarea=60,032，model=60,032，**无 maxlength 属性，不裁剪** | 草稿 v3 SKILL.md body=60,032，HEAD/TAIL 标记完整，size_bytes=60,050（UTF-8），**不裁剪** |
| B | changelog 粘贴 3,000 字符 | **立即被裁到 2,048**（原生 maxlength），无计数器、无提示 | — |
| D | 元数据 description 粘贴 1,500 字符 | **立即被裁到 1,024**（原生 maxlength），无计数器、无提示 | — |
| E | skill_md 粘贴 307,217 字符（300KB） | 不裁剪（textarea=model=307,217），提交按钮可用 | 服务端 400 明确拒绝：`SKILL.md 不合规：技能文件超过 262144 字节上限（实测 307217）`（非静默裁剪） |

原始数据：`d5_repro_part1.json` / `d5_repro_part2.json`（browser workspace）。

## 排除项（lead 假设逐条证伪）

1. **JS 层 watcher/computed/slice/提交截断**：`SkillDetailView.vue` 全部 watch 仅
   selectedVersionId / diff 对 / 编辑表单回填三处，均不触 skill_md/feForm.body；
   `submitCreateVersion` 直传 `skill_md: cvForm.skill_md`，无 slice/substring；
   全仓 `.slice(/.substring(/.substr(` 扫描与技能正文无关（仅 change_summary 200 摘要、
   profileInline 码点装配、Diff 分页、format 掩码）。
2. **全局 maxlength / Element Plus 组件改写**：`main.ts` 仅 locale+图标注册；
   element-plus 实装 2.14.8 源码确认：仅当显式传 `maxlength` 且 `countGraphemes` 时
   才 JS 截断，否则透传原生 maxlength；skill_md/fe-body 未传 maxlength → 原生属性为 null。
3. **后端裁剪**：后端（部署基线 b81a007 与当前 ce42a1b 同口径）为**拒绝式**校验——
   pydantic `skill_md max_length=262144`、`changelog max_length=2000`、
   `description max_length=1000`、`display_name max_length=128`、`name max_length=200`
   （服务层正则 `^[a-z0-9][a-z0-9_-]{1,62}$` 实际限 64）；
   `validate_skill_file_body` 单文件 >256KB raise、版本 >2MiB raise、文件数 >64 raise。
   MSW 镜像同口径（400 拒绝，不裁剪）。**根因不在后端，无需转 backend_dev。**

## 裁剪点定位（精确）

- `SkillDetailView.vue` cv-changelog `maxlength="2048"`（>后端 2000）
- `SkillDetailView.vue` 元数据编辑 description `maxlength="1024"`（>后端 1000）、display_name 128
- `SkillsView.vue` 创建/编辑 description `maxlength="1024"`（>后端 1000）、display_name 128、slug 64
- 以上字段均**无 show-word-limit** → 超限静默裁剪，用户无感知（= 人类反馈的现象）

## 修复（本卡前端部分，与 API 对齐、不静默裁剪）

1. 全部受限字段加 `show-word-limit` 可见计数器（裁剪不再静默）。
2. 上限对齐后端：changelog 2048→2000、description 1024→1000（display_name 128、slug 64 与后端一致，保留）。
3. skill_md / fe-body 编辑器：新增实时 UTF-8 字节计数提示 + 提交前显式守卫
   （单文件 ≤256KB、版本合计 ≤2MB，与后端逐字同口径），超限禁用提交并字段级报错，
   不再「提交后才被服务端 400」。
4. MSW 镜像补 changelog ≤2000 校验（422，与 pydantic 同口径）。

## D6 根因（同卡）

`navigator.clipboard.writeText` 需安全上下文；`http://192.168.112.55` 下
`navigator.clipboard === undefined` → 4 处调用点 catch 弹「浏览器不允许自动复制」。
修复：`src/utils/clipboard.ts` 统一工具，clipboard 缺失/拒绝时回退
`document.execCommand('copy')`（临时 textarea select+copy）。