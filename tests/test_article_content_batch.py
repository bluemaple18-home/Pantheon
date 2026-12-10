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


def test_locale_batch_preserves_reader_and_rebuilds_changed_registry() -> None:
    """語系索引只接合法來源；撤下、變更與新一批均沿原讀者語意。"""
    script = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { buildArticleContent, createArticleContentBatch } from './app/web/static/article-meta.js';
const source = fs.readFileSync('./app/web/static/article-meta.js', 'utf8');
const moduleUrl = new URL('./app/web/static/article-meta.js', import.meta.url);
const imported = async name => import(new URL(source.match(new RegExp('from\\s+["\'](\\./' + name + '\\.js[^"\']*)["\']'))[1], moduleUrl));
const { ARTICLE_REGISTRY, listArticleRecords, getArticlePath } = await imported('article-registry');
const { ARTICLE_LOCALE_REGISTRY, localizedArticlePath } = await imported('article-locales');
const origin = 'https://www.mysticpantheon.com';
const compare = (batch, path) => assert.deepStrictEqual(batch(path, origin), buildArticleContent(path, origin), path);
const batch = createArticleContentBatch();
for (const locale of ['en', 'ja', 'ko']) {
  const record = ARTICLE_LOCALE_REGISTRY.find(row => row.locale === locale);
  assert.ok(record);
  compare(batch, localizedArticlePath(record.sourcePath, locale));
}
for (const path of ['/articles', '/topics/astrology', '/en/articles/unknown/missing', '/ja/articles/astrology/astrology-0307/']) compare(batch, path);
const record = ARTICLE_LOCALE_REGISTRY[0];
const saved = {...record};
const path = localizedArticlePath(record.sourcePath, record.locale);
record.sourcePath = '/articles/unknown/not-the-source';
compare(createArticleContentBatch(), path);
Object.assign(record, saved);
record.articleId = 'NOT-THE-SOURCE-ID';
compare(createArticleContentBatch(), path);
Object.assign(record, saved);
ARTICLE_LOCALE_REGISTRY.splice(0, 1);
compare(createArticleContentBatch(), path);
ARTICLE_LOCALE_REGISTRY.unshift(record);
const sourceArticle = listArticleRecords().find(row => row.id === record.articleId);
ARTICLE_REGISTRY.push({...sourceArticle, id:'LOCALE-BATCH-NEW', serial:'999998', slug:'locale-batch-new', urlSlug:'locale-batch-new'});
const added = listArticleRecords().find(row => row.id === 'LOCALE-BATCH-NEW');
const addedPath = getArticlePath(added);
ARTICLE_LOCALE_REGISTRY.push({...record, articleId:added.id, sourcePath:addedPath, title:'新增語系批次驗收'});
const newBatch = createArticleContentBatch();
compare(newBatch, localizedArticlePath(addedPath, record.locale));
assert.equal(newBatch(localizedArticlePath(addedPath, record.locale), origin).title, '新增語系批次驗收');
console.log(JSON.stringify({locales:3, invalidSource:true, invalidId:true, unpublished:true, added:true}));
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script],
                            check=True, capture_output=True, text=True, timeout=60)
    assert json.loads(result.stdout) == {
        "locales": 3, "invalidSource": True, "invalidId": True,
        "unpublished": True, "added": True,
    }
