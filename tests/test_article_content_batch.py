"""批次索引須與原正文 builder 全等，且新一批讀到當批資料。"""
import json
import subprocess


def test_article_content_batch_matches_original_after_update_and_addition() -> None:
    script = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { buildArticleContent, createArticleContentBatch } from './app/web/static/article-meta.js';
const source = fs.readFileSync('./app/web/static/article-meta.js', 'utf8');
const registryImport = source.match(/from\s+["'](\.\/article-registry\.js[^"']*)["']/)[1];
const registry = await import(new URL(registryImport, new URL('./app/web/static/article-meta.js', import.meta.url)));
const { ARTICLE_REGISTRY, listArticleRecords, getArticlePath } = registry;
const origin = 'https://www.mysticpantheon.com';
const fallbacks = ['/articles', '/articles/astro', '/topics/astrology',
  '/articles/astro/moon-sign-meaning', '/articles/fortune/bazi-meaning',
  '/en/articles/astrology/astrology-0002', '/ja/articles/astrology/astrology-0307',
  '/articles/unknown/missing', '/articles/astrology/astrology-0002/'];
const rounds = [];
for (let round = 0; round < 2; round++) {
  if (round === 1) {
    const record = ARTICLE_REGISTRY[0];
    record.title = '效能回歸：更新一篇文章';
    record.description = '本批資料更新後必須立即使用當批摘要、日期與推薦索引。';
    record.published = '2026-12-05';
    record.updated = '2026-12-06';
    ARTICLE_REGISTRY.push({ ...record, id:'PERF-BATCH-NEW', serial:'999999',
      slug:'performance-batch-new', urlSlug:'performance-batch-new', title:'效能回歸：新增一篇文章' });
  }
  const batch = createArticleContentBatch();
  const records = listArticleRecords();
  const paths = [...records.map(getArticlePath), ...fallbacks];
  for (const path of paths) {
    const defaults = { author:'Pantheon 編輯部', updated:'' };
    assert.deepStrictEqual(batch(path, origin, defaults), buildArticleContent(path, origin, defaults), path);
  }
  if (round === 1) {
    const added = records.find(a => a.id === 'PERF-BATCH-NEW');
    assert.ok(added);
    assert.equal(batch(getArticlePath(added), origin).title, '效能回歸：新增一篇文章');
  }
  rounds.push({round, articles:records.length, paths:paths.length});
}
console.log(JSON.stringify(rounds));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            check=True, capture_output=True, text=True, timeout=600)
    rounds = json.loads(result.stdout)
    assert rounds[1]["articles"] == rounds[0]["articles"] + 1
    assert rounds[0]["paths"] == rounds[0]["articles"] + 9
