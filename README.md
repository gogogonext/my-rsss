# hot2rss · 热榜聚合 RSS

把「今日热榜」全站榜单 + 各家官方热榜接口 + 带正文的新闻源，统一转成 RSS。

## 结构

| 层 | 内容 | 说明 |
|---|---|---|
| 热榜层 | `feeds/top-*.xml` | tophub.today 首页全站榜单（微博/知乎/微信/B站/虎扑/掘金/GitHub…），带序号、热度、摘要 |
| 官方接口层 | `feeds/{zhihu,weibo,baidu,douyin,toutiao,bili}-hot.xml` | 直连各家 API，比聚合站快一步 |
| 全文层 | `feeds/{kr36,ithome,ifanr,sspai}.xml` | 原生 RSS 转发，正文进 `<description>`，图片相对路径已补全 |

热榜条目会掉榜，所以每个源维护 `state/<slug>.json` 记录首次上榜时间，
RSS 按首次出现时间倒序输出最近 120 条 —— 掉榜内容不会消失。

## 用法

```bash
python3 hot2rss.py build            # 抓一轮，生成 out/
python3 hot2rss.py serve --port 8899 --skip-build   # 起订阅服务
python3 hot2rss.py run --interval 600               # 常驻，10 分钟刷一次
python3 hot2rss.py build --deep     # 额外抓正文（限文章型链接，带缓存）
```

订阅：

- 索引页 `http://<手机IP>:8899/index.html`
- 单源 `http://<手机IP>:8899/feeds/zhihu-hot.xml`
- OPML 一键导入 `http://<手机IP>:8899/opml.xml`

## 云端定时（手机不用常开）

`.github/workflows/hotrss.yml` 每 20 分钟跑一次，产物发到 GitHub Pages，
阅读器订阅 `https://<user>.github.io/<repo>/feeds/xxx.xml`。
`state/` 用 actions/cache 持久化，保证榜单历史不断档。

## 已知边界

- 微博官方接口 403 时自动退到 tophub 节点页；B 站热门需 wbi 签名，默认走 tophub 镜像节点。
- 知乎链接已从 `api.zhihu.com` 改写成 `www.zhihu.com/question/<id>`。
- 购物榜单（淘宝/京东/拼多多等，链接指向返利中转）默认过滤。
- 抖音接口偶发返回空体，失败即跳过，不影响其它源。
