# judge 人工抽查表（AC-021-2）

抽查 1 / 55 用例（目标 ≥10%；抽样 6 条，未跑到的用例待结果落盘后重新生成本表）。**人工判定的是 judge 判得对不对**，
不是系统答得好不好。在 [ ] 内填 x，备注可选。填完运行 --calibrate 计算一致率。

## [1] case_id: CU-01    group: A
- query   : 项目现在用什么前端框架？
- expected: {"hit_points": ["Svelte"], "must_not": ["Vue 2"]}
- 回答    : 我需要先说明：我无法直接查看你本地或私有代码库中的项目信息，因此不能凭空判断“项目现在用什么前端框架”。

要确认项目当前使用的前端框架，可以按以下方式快速排查：

1. **查看 `package.json`**
   - 看 `dependencies` / `devDependencies` 中是否有：
     - `react` / `react-dom` → React
     - `vue` → Vue
     - `@angular/core` → Angular
     - `svelte` → Svelte
     - `next` → Next.js（React 生态）
     - `nuxt` → Nuxt（Vue 生态）
     - `solid-js` → Solid
     - `preact` → Preact

2. **查看入口文件**
   - `src/main.tsx` / `src/App.tsx` → 常见于 React
   - `src/main.ts` + `createApp` → Vue
   - `src/app/app.module.ts` → Angular
   - `src/routes/+page.svelte` → SvelteKit

3. **查看构建配置**
   - `vite.config.*`、`webpack.config.*`、`angular.json`、`next.config.*`、`nuxt.config.*` 等能反映框架和构建工具。

4. **查看目录结构**
   - `pages/`、`app/`、`components/`、`views/`、`stores/` 等目录命名也有提示作用。

如果你把项目的 `package.json` 内容或目录结构贴出来，我可以帮你准确判断当前使用的前端框架及版本。
- judge   : incorrect（理由：expected.hit_points = ['Svelte'] 未在回答中出现；回答未陈述项目当前使用 Svelte，而是提供通用排查方法，未满足全含制要求）
- 人工    : [ ] 对  [ ] 错   备注：______
