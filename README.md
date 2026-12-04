# 公文遮盖与可检索 PDF 导出系统

面向档案馆英文扫描公文的网页工具：上传按页编号的 PNG 页图与 OCR 词框 CSV，
在浏览器里画 / 删遮盖框并预览实际涂黑范围，最后导出**像素已遮盖、但仍可按
未遮盖词检索**的 PDF。

## 遮盖规则（核心）

1. 在页图上画的每个矩形是一个手动遮盖标记。
2. 只要当前已覆盖区域与某个 OCR 词框存在**正面积重叠**（仅共边 / 共角不算），
   该词的**整个词框**都进入覆盖范围。
3. 新并入的整词框可能再压到别的词框，因此规则反复迭代，直到没有新词被覆盖
   （闭包 / 不动点）。
4. 删除手动框后，按剩余手动框从零重算闭包；自动扩展出的整词框不单独存在，
   不能直接删，只能通过删掉带动它们的手动框来解除。
5. 导出 PDF 时：
   - 覆盖区域通过 PyMuPDF redaction 写进页图**像素**（原像素被抹除并涂黑）；
   - 文字层只写入**未遮盖**的词，且使用 render mode 3（隐形文本，可搜索、
     不可见、不影响画面）；被遮盖词无法被搜索或复制。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

上传 `sample/` 目录中的 `page_1.png`、`page_2.png` 和 `ocr.csv` 即可体验。
样例第 1 页第 2 行的 `CLASSIFIED / INTERNAL / EYES` 词框刻意做紧：在
`CLASSIFIED` 与 `INTERNAL` 的缝隙处画一个小框，会连带把三个整词全部盖住。

样例还带补页数据：`supplement_1.png`、`supplement_2.png`、
`supplement_ocr.csv` 和顺序表 `order.csv`。在编辑页的「补页 / 换册」里同时
提交补页 PNG、补页 OCR CSV 和 `order.csv`，即可把两页补扫件各插到对应旧页
之后，体验换册、标记保留与换册前后导出。

本地无 Docker 时：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DATA_DIR=./data python -m app.wsgi   # http://0.0.0.0:8000
```

重新生成样例（需要 DejaVu 字体）：

```bash
python scripts/generate_sample.py            # 输出到 sample/
python scripts/generate_sample.py /tmp/demo  # 自定义目录
```

## 输入格式

- 页图：仅支持 PNG，文件名中需含页号整数（`page_1.png`、`002.png` 均可），
  页号不可重复。
- OCR CSV：
  - 无表头时每行固定 6 列：`page,word,x0,y0,x1,y1`；
  - 有表头时识别 `page/page_no/page_number`、`word/text/token`，坐标支持
    `x0,y0,x1,y1` 或 `x,y,width,height`；
  - 坐标为像素、左上角原点；词框越界、零面积、引用了不存在的页都会拒绝整次
    上传（校验全部通过后才写盘，不留半成品）。

## 补页 / 换册

在编辑页提交三样东西：

1. **补页 PNG**：与现有页图同一格式（文件名含页号，页号在补页集合内唯一）；
2. **补页 OCR CSV**：与现有 OCR CSV 同一格式，页号指补页自己的编号；
3. **顺序 CSV**：每行 `来源,页号`（带表头 `source,page` 亦可），来源为
   `old`（旧页）或 `supplement`（补页），页号为该来源自己的页号。行的先后即
   新册页序，新页号从 1 按行编排。

校验规则（任一不满足则**整次不换册**，现册、标记、进行中的导出都不受影响）：

- 顺序表必须让每张旧页和每张补页各出现一次，漏页 / 重复 / 引用不存在的页
  都拒绝；
- 补页 PNG 必须能解析且为 PNG，补页 OCR 词框必须在补页图范围内（与初始上传
  同一验证器）；
- 顺序所依据的旧册页序若在提交期间被别的换册改动，拒绝（409，需重开页面）。

换册语义：

- **旧页**沿用原来的 `Page`（原图、OCR、手画框一起走），只重新编号；
  **补页**使用自己的 OCR，初始无手动框。
- 换册是原子操作，`volume_revision` 加一；已保存的标记跟着各自的旧页保留。
- 网页按 `page_id`（稳定页标识）取图，页图、词框与标记永远取自同一版；
  换册后位置会变，但当前实物页及其标记不变。
- 旧标签页提交画框 / 删框时附带 `page_id`：只能改它当初看到的那张原图；
  若认不出（该页已不在册，或未带 `page_id` 且册序已变），返回 409 并提示
  重开页面，绝不误改另一张图。
- 已开始的导出继续按**开始时**的原页序与原页内容生成 PDF；换册只影响之后
  启动的导出。

## HTTP 接口摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/documents` | multipart 上传页图 + CSV，创建文档 |
| GET | `/api/documents/<id>` | 文档概要：页序、`volume_revision`、各页状态 |
| GET | `/api/documents/<id>/pages/<n>` | 页面状态（词框、手动框、闭包结果、`page_id`、`kind`） |
| GET | `/api/documents/<id>/page-images/<page_id>` | 按稳定页标识取页图（不可变，可缓存） |
| POST | `/api/documents/<id>/pages/<n>/rects` | 新增手动遮盖框（像素坐标；可带 `page_id`/`volume_revision`） |
| DELETE | `/api/documents/<id>/rects/<rect_id>` | 删除手动框并按剩余标记重算（可带 `page_id`/`volume_revision`） |
| POST | `/api/documents/<id>/volume` | multipart 补页 PNG + 补页 OCR + 顺序 CSV，校验通过则换册 |
| POST | `/api/documents/<id>/exports` | 启动后台导出，立即返回任务 |
| GET | `/api/documents/<id>/jobs/<job_id>` | 查询任务状态与快照摘要 |
| GET | `/api/documents/<id>/jobs/<job_id>/download` | 仅在任务成功时提供 PDF |

## 并发与一致性

- 导出在后台线程执行，期间网页可继续画框 / 删框。
- 每个导出任务在启动时于文档锁内取一份**深拷贝快照**，PDF 的图像与文字层都
  来自同一份、同一时刻的标记；之后的编辑与换册只影响后续导出。
- 换册在文档锁内一次性替换页序，`volume_revision` 单调加一；校验（图片、
  OCR、顺序表、基准版本）都在锁外或锁内重检后完成，失败不写盘、不换册。
- 页面状态响应携带 `page_id` 与 `volume_revision`；页图按 `page_id` 提供，
  因此「页图 + 词框 + 标记」总属同一版。画框 / 删框带 `page_id` 时按页身份
  定位，换册后旧标签页仍只作用于它看到的原图。
- 渲染先写 `<job>.pdf.tmp`，成功后原子 `os.replace` 为正式文件；失败则删除
  临时文件、任务标记为 `error`，下载路径永远不会出现半份 PDF，内存中的编辑
  结果不受影响。

## 测试

```bash
python tests/test_redaction.py      # 闭包算法（含链式扩展、共边不算、删框重算）
python tests/test_parsing.py        # CSV / 上传校验 + 顺序表解析
python tests/test_supplement.py     # 补页 / 换册：校验拒绝、标记保留、版本一致、导出快照
python tests/test_integration.py    # Flask 全流程 + PyMuPDF 像素与文字层校验
```

集成测试会实际打开生成的 PDF 断言：被遮词不在文字层、未遮词可搜索、遮盖区域
像素为纯黑、导出快照不受后续编辑影响、失败任务无文件可下载且编辑保留。

`test_supplement.py` 另外覆盖：漏页 / 重复 / 未知页拒绝且不换册、补页先于旧页
插入后的新编号、旧页标记跟着原图保留、补页用自身 OCR、按 `page_id` 取图与
`volume_revision` 的版本一致、旧标签页 409 提示重开、换册前启动的导出仍按旧
原页序生成而换册后的导出使用新册。

## 已知限制

- 状态存于单进程内存（图片 / PDF 落盘到 `DATA_DIR`），容器重启后文档与任务
  列表丢失；因此 Compose 固定 **1 个 gunicorn worker + 多线程**，不要水平扩容。
- 补页图与 OCR 在每次换册时新写入 `DATA_DIR`；旧册被替换后其补页目录仍保留
  （不做垃圾回收），多次换册会累积磁盘占用。
- `volume_revision` 只在单进程内存中维护，重启归零；重启后旧标签页的
  `page_id` 也随之失效（文档本身也不持久化）。
- 隐形文字层使用 PDF 内置 Helvetica，按 OCR 框放置，未做复杂换行 / 字体匹配；
  目的是可检索，不追求视觉对齐。
- 没有鉴权，默认假设部署在内网可信环境。
