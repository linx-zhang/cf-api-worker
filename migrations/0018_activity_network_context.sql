-- 网络上下文补全：边缘机房、运营商、时区。
--
-- 这些字段和 ip / country / region / city 一样，是「请求当时被 Cloudflare 看到
-- 的样子」，写入时一次性固化，之后不再反查：同一 ip 明天可能从别的机房、别的
-- 运营商进来，事后补算只会得到一个不存在的历史答案。
--
-- colo        三字码边缘节点（SIN / HKG / NRT…），与 CF 面板一致，存原样大写。
-- asn         AS 号，整数（AS4134 → 4134）。为 0 或缺失时留 NULL。
-- as_organization  运营商 / 机房名，最长见 "China Telecom Backbone"。
-- timezone    IANA 名（Asia/Shanghai），可直接喂 Intl.DateTimeFormat。
--
-- 都是可空列：老行没有这段数据，编不出来也不该编。
ALTER TABLE activity_events ADD COLUMN colo TEXT;
ALTER TABLE activity_events ADD COLUMN asn INTEGER;
ALTER TABLE activity_events ADD COLUMN as_organization TEXT;
ALTER TABLE activity_events ADD COLUMN timezone TEXT;