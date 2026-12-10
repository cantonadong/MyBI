# 公司发布规则

用户说「发布到公司」时，执行以下完整流程：

1. 确认本地 `main` 包含本次要发布的全部项目代码和产物，包含 `MyBI.exe`。将尚未提交的发布内容提交到 `main`，登录凭据、环境配置和运行数据留在各自环境。
2. 使用公司 Git 账号，通过 `company` 远端将本地 `main` 同步到公司项目仓库 `Ninja-Kiwi/NKBI` 的 `main`。公司仓库统一使用 `main`。核对公司远端 `main` 与本地发布提交一致。
3. 通过 SSH 登录公司服务器，将 `/root/NKBI/app` 更新到已核对的公司 `main` 发布提交，按项目的 Linux 部署流程更新依赖并重启 MyBI 服务。
4. 核对服务器部署提交与公司 `main` 一致，确认重启后的服务健康检查通过。向用户报告发布提交、服务状态和内网访问地址 `http://192.168.10.21:8000`。

公司版与个人版是同一份代码，差异只放在服务器环境配置里：公司版不提供云同步（设置 → 导出 → 云同步），由服务器 `/root/NKBI/.env` 的 `MYBI_CLOUD_SYNC=false` 关闭（`deploy/linux/install.sh` 会自动写入），关闭后界面隐藏、接口不可用、不会定时同步。个人电脑不设置该变量，默认开启。

# Project UI rules

- Follow `docs/ui-guidelines.md` (shared UI/UE rules derived from the Reports and Settings pages): reuse its tokens, page layouts, components and feedback patterns for every new page and feature, and add any new shared pattern to it.

- Icons come only from Lucide (https://github.com/lucide-icons/lucide), through the `lucide-react` package mapped by name in `frontend/src/Icon.tsx` (static SVGs in `frontend/public` also use Lucide geometry). Do not draw custom icons.
- Properties sidebar interaction: a secondary settings group is a single drill-in row (name on the left, current value and `›` on the right) that opens the group as a sub-page with a back button (`PropertyDrill`), not an inline collapsible section.
- Keep buttons compact and sized to their labels; do not stretch them across available space. Repeated row actions must have equal widths and align.
- Toasts last 3 seconds in total and fade out before disappearing. Exception: the delete toast with an undo button lasts 10 seconds, and undo works for that whole time.

- Keep all interface elements visually consistent: reuse the existing palette, typography, control sizes, borders, corner radii, spacing, and hover, focus, and disabled states. This includes chart-rendered controls such as legend reset buttons.
- All new and changed interface text must support Simplified Chinese and English through the shared localization module. The default language follows the browser; users may select Simplified Chinese or English in Settings. Do not translate user-provided data, field names, or report titles.
- Follow the user's global working rules: work directly on main and do not run tests unless explicitly requested.
- Numeric formats are display settings only: integer, decimal, and percentage must preserve the original source values and calculation precision. Decimal display and the default decimal setting allow 1–8 decimal places; integer display uses 0.
- UI terminology: the second sidebar is the toolbar; the right sidebar is the properties sidebar. Filter controls are added from the toolbar, appear on the canvas, and are configured in the properties sidebar after selection.
- Filtering is controlled exclusively through toolbar-added canvas filters. Do not expose per-chart filter modes or apply legacy hidden filter conditions.
- Exception: a chart may carry its own dimension value conditions ("维值过滤" drill-in in the properties sidebar, `config.valueFilters`): any number of text/date dimensions of its dataset, each excluding or keeping only checked values. This is a visible per-chart data-scope setting that affects only that chart, not a canvas filter. Legacy `config.excludedValues` is read as exclude conditions on the dimensions the chart uses until the chart is edited.
- Filter controls can use only text and date dimensions, never numeric fields. This applies to field choices, cascading defaults, and restored saved filters.
- All data lists use pagination with 10 rows per page.
