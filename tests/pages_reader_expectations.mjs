import {listArticleRecords,getArticlePath} from './app/web/static/article-registry.js';
import {listArticleLocaleRecords,localizedArticlePath} from './app/web/static/article-locales.js';
import {createArticleContentBatch} from './app/web/static/article-meta.js';
const byId=new Map(listArticleRecords().map(x=>[x.id,x]));const build=createArticleContentBatch();
const locales=listArticleLocaleRecords().filter(record=>record.origin!=='native').map(record=>{const article=byId.get(record.articleId);const sourcePath=getArticlePath(article);const path=localizedArticlePath(sourcePath,record.locale);return {...build(path,'https://www.mysticpantheon.com'),path,sourcePath,published:article.published||'',updated:article.updated||''};});
console.log(JSON.stringify(locales));