const $=id=>document.getElementById(id);
let state={searches:[],collections:[],sources:[],archived_sources:[],jobs:[],settings:{}}, active=null, page=1, current=[], selected=new Map(), renderKey='', toastTimer, postsRequest=0, perPage=48, totalPages=1, resultSort='post_newest', pageLoading=false;
function toast(message,error=false){$('toast').textContent=message;$('toast').className=error?'error':'';clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').classList.add('hidden'),6500)}
function el(tag,text,cls){const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(cls)node.className=cls;return node}
function activeSearch(){return typeof active==='string'&&active.startsWith('g-')?state.collections?.find(g=>'g-'+g.id===active):state.searches.find(s=>s.id===active)}
function activePath(id=active){return typeof id==='string'&&id.startsWith('g-')?'/collections/'+id.slice(2):'/searches/'+id}
function hasSearch(id){return typeof id==='string'&&id.startsWith('g-')?state.collections?.some(g=>'g-'+g.id===id):state.searches.some(s=>s.id===id)}
function allSources(){return [...(state.sources||[]),...(state.archived_sources||[])]}
function postSource(post){return allSources().find(s=>s.id===post.source_id)||activeSource()}
function activeSource(){return allSources().find(s=>s.id===activeSearch()?.source_id)||state.source} function sourceBase(){return activeSource()?.url||''}
function sourcePost(id){return sourceBase()+(activeSource()?.post_path||'/post/show/')+id}
function safeURL(value,source=activeSource()){try{const u=new URL(value);if(u.protocol==='https:'&&!u.username&&!u.password&&(!u.port||u.port==='443'))return u.href}catch{}return null}
let removingSelected=false;
function downloadableSelection(){
  return [...selected].filter(([,downloadable])=>downloadable).map(([id])=>id);
}
function setBusyControls(){const found=activeSearch(),busy=found?.busy,runnable=found?.children?found.children.some(id=>state.searches.some(s=>s.id===id&&s.enabled)):found?.enabled;$('resume').disabled=!found||!runnable||!!found.complete||(!found.children&&busy);$('refresh').disabled=!found||!runnable||(!found.children&&busy);$('select-page').disabled=pageLoading||!current.length;const downloadable=downloadableSelection().length;$('download-selected').disabled=!downloadable||!state.settings.default_path||removingSelected;$('download-selected').textContent=downloadable?`Download selected (${downloadable})`:'Download selected';$('remove-selected').disabled=!selected.size||removingSelected;$('remove-selected').textContent=removingSelected?'Removing selected…':selected.size?`Remove selected (${selected.size})`:'Remove selected';$('download-all').disabled=!found?.available||!state.settings.default_path}
const expandedCollections=new Set();
function renderLibrary(){const root=$('search-list');root.replaceChildren();if(!state.collections?.length){root.append(el('p','No searches yet.','muted'));return}for(const group of state.collections){const key='g-'+group.id,wrapper=el('div',undefined,'collection-group'),row=el('div',undefined,'library-row'),toggle=el('button',expandedCollections.has(group.id)?'▾':'▸','group-toggle');toggle.setAttribute('aria-label',`Toggle sites for ${group.display_name||group.tags}`);toggle.setAttribute('aria-expanded',String(expandedCollections.has(group.id)));toggle.onclick=()=>{expandedCollections.has(group.id)?expandedCollections.delete(group.id):expandedCollections.add(group.id);renderLibrary()};const button=el('button',group.display_name||group.tags,'saved'+(active===key?' active':''));button.append(el('small',`${group.count.toLocaleString()} saved · ${group.children.length} sites · ${group.exhausted} exhausted`));button.onclick=()=>choose(key);const remove=el('button','Delete','delete-search');remove.setAttribute('aria-label',`Delete collection ${group.display_name||group.tags}`);remove.onclick=()=>deleteSearch(key);row.append(toggle,button,remove);wrapper.append(row);if(expandedCollections.has(group.id)){const children=el('div',undefined,'library-children');for(const id of group.children){const child=state.searches.find(s=>s.id===id);if(!child)continue;const item=el('div',undefined,'library-row'),button=el('button',child.site_name,'saved'+(active===id?' active':''));button.append(el('small',`${child.count.toLocaleString()} saved · ${child.complete?'Exhausted':child.busy?'Searching':child.last_crawl?.status==='error'?'Search failed':!child.enabled?'Disabled':child.refresh_pending?'Newer-post check incomplete':'More results available'}`));button.onclick=()=>choose(id);const remove=el('button','Delete','delete-search');remove.setAttribute('aria-label',`Delete site search ${child.site_name}`);remove.onclick=()=>deleteSearch(id);item.append(button,remove);children.append(item)}wrapper.append(children)}root.append(wrapper)}}
function renderPosts(){const grid=$('grid'),signature=visiblePostSignature(current,$('previews').checked);if(current.length&&grid.dataset.postSignature===signature){refreshPostCardStates(grid,current,selected,state.settings.default_path);return}const previousCount=grid.children.length,append=current.length>previousCount&&previousCount>0&&grid.dataset.postSignature===visiblePostSignature(current.slice(0,previousCount),$('previews').checked);grid.dataset.postSignature=current.length?signature:'';if(append)refreshPostCardStates(grid,current,selected,state.settings.default_path);else grid.replaceChildren();if(!current.length){const empty=el('div',undefined,'empty'),found=activeSearch(),children=found?.children?state.searches.filter(s=>found.children.includes(s.id)):found?[found]:[],failed=children.filter(s=>s.last_crawl?.status==='error'),busy=children.some(s=>s.busy);empty.append(el('strong',failed.length?'Some sites could not be searched':busy?'Search still in progress':'No matching results'),el('p',failed.length?'An API failure is different from zero matches. See the site errors below or expand Activity.':busy?'Results will appear as queued sites finish.':downloadFilter()!=='all'?'Try a different download status or tag filter.':'Each site uses its own tags and filters. Try another tag or clear the local filter.'));for(const child of failed)empty.append(el('p',child.site_name+': '+child.last_crawl.message));grid.append(empty);return}for(const p of (append?current.slice(previousCount):current)){const card=el('article',undefined,'card'),thumb=el('div',undefined,'thumb'),preview=safeURL(p.preview_url,postSource(p)),localPreview=p.downloaded?'/api/posts/'+p.record_id+'/thumbnail':null;card.dataset.recordId=p.record_id;if($('previews').checked&&(localPreview||preview)){const img=el('img');img.src=localPreview||preview;img.alt=`Preview of post ${p.id}`;img.loading='lazy';img.referrerPolicy='no-referrer';img.onerror=()=>{if(localPreview&&img.src.includes('/thumbnail')&&preview){img.src=preview;return}if(!img.dataset.retried){img.dataset.retried='1';enqueuePreviewFallback(img,p.record_id,()=>{thumb.replaceChildren(el('span','PREVIEW UNAVAILABLE'));thumb.title='The source thumbnail could not be loaded. Use View post to check the original.'})}else{thumb.replaceChildren(el('span','PREVIEW UNAVAILABLE'));thumb.title='The source thumbnail could not be loaded. Use View post to check the original.'}};thumb.append(img)}else{thumb.textContent=!$('previews').checked?'PREVIEW HIDDEN':p.preview_url?'INVALID PREVIEW URL':'PREVIEW NOT PROVIDED';if(p.preview_url)thumb.title='Preview URLs must use HTTPS without embedded credentials or a custom port.'};const body=el('div',undefined,'card-body'),top=el('div',undefined,'card-top'),label=el('label'),check=el('input');check.type='checkbox';updatePostSelection(check,p,selected);check.onchange=()=>{check.checked?selected.set(p.record_id,canQueuePost(p)):selected.delete(p.record_id);setBusyControls()};label.append(check,el('span',`#${p.id}`));top.append(label,el('span',(postSource(p)?.rating_labels||{})[p.rating]||p.rating,'badge'+(p.rating===postSource(p)?.safe_rating?' safe':'')));if(p.downloaded)top.append(el('span','Saved','badge done'));const tags=el('p',p.tags||p.metadata_note||'No tags provided','tagline');tags.title=p.tags||p.metadata_note||'';const foot=el('div',undefined,'card-foot'),link=el('a','View post ↗');link.href=p.post_url;link.target='_blank';link.rel='noopener noreferrer';foot.append(el('span',`${p.width} × ${p.height}`),link);const download=el('button',p.queued?'Queued':p.downloaded?'Open saved file':'Download','entry-download');download.disabled=p.queued||(!p.downloaded&&!state.settings.default_path);download.onclick=()=>p.downloaded?window.open(`/api/posts/${p.record_id}/file`,'_blank','noopener'):queueDownloads([p.record_id]);const skip=el('button','Skip post','entry-skip');skip.title='Skip this post and posts linked through shared files, and delete their downloaded files';skip.onclick=()=>skipPost(p.record_id);body.append(el('small',p.site_name||'','muted'),top,tags,foot,download,skip);card.append(thumb,body);grid.append(card)}}
const activityKinds = ['download', 'crawl'];
const activityPage = {download: 1, crawl: 1};
const queueActionButtons = ['clear-queue', 'stop-downloads', 'restart-stopped', 'clear-errors', 'clear-completed', 'retry-failed'];
let queueActionRunning = false;
let dismissingBulkHistory = false;

function renderActivityTotals() {
    const counts = state.activity || {};
    const bulk = state.bulk_downloads || [];
    const bulkQueueing = bulk.some(request => request.status === 'queueing');
    $('clear-queue').disabled = !(counts.queued || bulkQueueing);
    $('clear-completed').disabled = !counts.done;
    $('clear-errors').disabled = !(counts.error || counts.stopped);
    $('retry-failed').disabled = !counts.error;
    $('restart-stopped').disabled = !counts.stopped;
    const downloads = state.activity_by_kind?.download;
    $('stop-downloads').disabled = !(downloads?.running || downloads?.queued || bulkQueueing);
    if (queueActionRunning) for (const id of queueActionButtons) $(id).disabled = true;
    renderBulkDownloads(bulk);
    if (state.activity_by_kind) {
        for (const kind of activityKinds) renderActivitySummary(kind, state.activity_by_kind[kind]);
    }
}

async function dismissBulkHistory(path, button) {
    if (dismissingBulkHistory) return;
    dismissingBulkHistory = true;
    button.disabled = true;
    $('clear-bulk-history').disabled = true;
    try {
        const {dismissed} = await api(path, {});
        toast(dismissed === 1 ? '1 bulk request dismissed.' : `${dismissed.toLocaleString()} bulk requests dismissed.`);
        await activitySummaryPending;
        await refreshActivitySummary();
    } catch (error) {
        toast(error.message, true);
    } finally {
        dismissingBulkHistory = false;
        button.disabled = false;
        renderActivityTotals();
    }
}

$('clear-bulk-history').onclick = event => dismissBulkHistory('/bulk-downloads/clear-history', event.currentTarget);

function renderJobs() {
    for (const kind of activityKinds) {
        const paging = state.activity_pages[kind];
        activityPage[kind] = paging.page;
        $(kind + '-queue-page').textContent = `Page ${paging.page.toLocaleString()} of ${paging.total_pages.toLocaleString()}`;
        $(kind + '-queue-previous').disabled = paging.page <= 1;
        $(kind + '-queue-next').disabled = paging.page >= paging.total_pages;
        $(kind + '-queue-nav').classList.toggle('hidden', paging.total_pages <= 1);
        renderJobList(kind, state.jobs.filter(job => job.kind === kind));
    }
}

function renderBulkDownloads(requests) {
    const root = $('bulk-downloads');
    $('bulk-downloads-section').classList.toggle('hidden', !requests.length);
    $('clear-bulk-history').disabled = dismissingBulkHistory || !requests.some(request => request.status !== 'queueing');
    const signature = JSON.stringify(requests);
    if (root.dataset.signature === signature) return;
    const scroll = root.scrollTop;
    const focused = root.contains(document.activeElement) ? document.activeElement.dataset.requestId : null;
    root.replaceChildren();
    root.dataset.signature = signature;
    for (const request of requests) {
        const row = el('div', undefined, 'job');
        const details = el('div', undefined, 'details');
        const status = {queueing: 'Queueing', done: 'Queueing finished', cancelled: 'Queueing cancelled'};
        const counts = [
            `${request.scanned.toLocaleString()} scanned`, `${request.enqueued.toLocaleString()} queued`,
            `${request.already_saved.toLocaleString()} already saved`, `${request.already_queued.toLocaleString()} already queued`,
        ];
        if (request.errors) counts.push(`${request.errors.toLocaleString()} missing original media`);
        if (request.unavailable_sources) counts.push(`${request.unavailable_sources.toLocaleString()} unavailable sites`);
        details.append(el('strong', request.label || 'Saved posts'), el('small', status[request.status]), el('small', counts.join(' · ')));
        row.append(details);
        if (request.status === 'queueing') {
            const cancel = el('button', 'Cancel queueing');
            cancel.dataset.requestId = String(request.id);
            cancel.onclick = () => action(() => api(`/bulk-downloads/${request.id}/cancel`, {}),
                result => result.cancelled ? 'Bulk queueing cancelled. Downloads already queued will continue.' : 'Bulk queueing has already ended.');
            row.append(cancel);
        } else {
            const dismiss = el('button', 'Dismiss');
            dismiss.dataset.requestId = String(request.id);
            dismiss.ariaLabel = `Dismiss ${request.label || 'bulk request'}`;
            dismiss.onclick = () => dismissBulkHistory(`/bulk-downloads/${request.id}/dismiss`, dismiss);
            row.append(dismiss);
        }
        root.append(row);
    }
    if (focused) root.querySelector(`button[data-request-id="${focused}"]`)?.focus({preventScroll:true});
    root.scrollTop = scroll;
}

function renderActivitySummary(kind, counts) {
    const finished = (counts.done || 0) + (counts.error || 0) + (counts.stopped || 0);
    const total = Object.values(counts).reduce((sum, count) => sum + count, 0);
    const parts = total ? [`${finished.toLocaleString()} / ${total.toLocaleString()} finished`] : ['No activity'];
    if (counts.running) parts.push(`${counts.running.toLocaleString()} running`);
    if (counts.queued) parts.push(`${counts.queued.toLocaleString()} queued`);
    if (counts.error) parts.push(`${counts.error.toLocaleString()} failed`);
    if (counts.stopped) parts.push(`${counts.stopped.toLocaleString()} stopped`);
    const summary = $(kind + '-activity-summary');
    const text = parts.join(' · ');
    if (summary.textContent !== text) summary.textContent = text;
    const progress = $(kind + '-activity-progress');
    progress.max = total || 1;
    progress.value = finished;
}

function renderJobList(kind, jobs) {
    const root = $(kind + '-jobs');
    const signature = JSON.stringify(jobs);
    if (root.dataset.jobSignature === signature) return;
    const scroll = root.scrollTop;
    const queue = document.createDocumentFragment();
    const history = document.createDocumentFragment();
    for (const job of jobs) {
        const pending = job.status === 'queued' || job.status === 'running';
        const failedPost = job.kind === 'download' && job.status === 'error' && job.post_url;
        const row = el(failedPost ? 'a' : 'div', undefined, failedPost ? 'job failed-download' : 'job');
        const details = el('div', undefined, 'details');
        if (failedPost) {
            row.href = job.post_url;
            row.target = '_blank';
            row.rel = 'noopener noreferrer';
            row.title = `Open original post #${job.post_id}`;
            row.setAttribute('aria-label', `Failed download #${job.id}: open original post #${job.post_id}`);
        }
        details.append(
            el('span', `${job.site_name || ''} · #${job.id} · ${job.progress}/${job.total}`),
            el('small', job.message || 'Waiting in queue')
        );
        if (failedPost) details.append(el('small', `Open post #${job.post_id} ↗`, 'post-link'));
        row.append(details, el('span', job.status, 'badge ' + job.status));
        if (job.status === 'stopped') {
            const restart = el('button', 'Restart');
            restart.onclick = () => action(() => api(`/jobs/${job.id}/restart`, {}), retryMessage);
            row.append(restart);
        }
        if (pending) {
            const stop = el('button', 'Stop');
            stop.onclick = () => action(() => api(`/jobs/${job.id}/stop`, {}), 'Stop requested.');
            row.append(stop);
            queue.append(row);
        } else {
            history.append(row);
        }
    }

    if (!queue.childElementCount) queue.append(el('p', 'No queued or running jobs.'));
    if (history.childElementCount) queue.append(el('h4', 'Recent history'), history);
    root.replaceChildren(queue);
    root.dataset.jobSignature = signature;
    root.scrollTop = scroll;
}
async function action(fn,message){try{const result=await fn();if(message)toast(typeof message==='function'?message(result):message);refreshSites();await refresh({fresh:true});return result}catch(e){toast(e.message,true)}}

let savedCrawlSitesKey = '';
function renderSavedCrawlSites() {
    const counts = new Map();
    for (const search of state.searches) {
        counts.set(search.source_id, (counts.get(search.source_id) || 0) + 1);
    }
    const sites = state.sources.filter(site => counts.has(site.id) && site.enabled && !site.needs_setup && !site.needs_credentials);
    const key = JSON.stringify(sites.map(site => [site.id, site.name, counts.get(site.id)]));
    if (key === savedCrawlSitesKey) return;
    savedCrawlSitesKey = key;
    const picker = $('saved-crawl-sites');
    const selectedSites = new Set([...picker.querySelectorAll('input:checked')].map(box => box.value));
    picker.replaceChildren();
    for (const site of sites) {
        const label = el('label', undefined, 'site-option');
        const box = el('input');
        box.type = 'checkbox';
        box.value = site.id;
        box.checked = selectedSites.has(box.value);
        const text = el('span', site.name);
        const count = counts.get(site.id);
        text.append(el('small', `${count} saved ${count === 1 ? 'search' : 'searches'}`));
        label.append(box, text);
        picker.append(label);
    }
    if (!sites.length) picker.append(el('p', 'No configured sites have saved searches yet.', 'muted'));
    updateSavedCrawlButton();
}

let savedCrawlSubmitting = false;
function updateSavedCrawlButton() {
    $('saved-crawl-submit').disabled = savedCrawlSubmitting || !$('saved-crawl-sites').querySelector('input:checked');
}

$('saved-crawl-sites').onchange = updateSavedCrawlButton;
$('saved-crawl-form').onsubmit = async event => {
    event.preventDefault();
    const sourceIds = [...$('saved-crawl-sites').querySelectorAll('input:checked')].map(box => Number(box.value));
    if (savedCrawlSubmitting || !sourceIds.length) return;
    savedCrawlSubmitting = true;
    updateSavedCrawlButton();
    try {
        await action(() => api('/searches/crawl-by-site', {
            source_ids: sourceIds,
            batches: Number($('saved-crawl-batches').value),
            mode: $('saved-crawl-mode').value,
        }), result => {
            const skipped = new Map();
            for (const {reason} of result.skipped) skipped.set(reason, (skipped.get(reason) || 0) + 1);
            const details = [...skipped].map(([reason, count]) => `${count} ${reason}`).join(', ');
            const message = `${result.queued} ${result.queued === 1 ? 'search' : 'searches'} queued.`;
            return details ? `${message} Skipped ${details}.` : message;
        });
    } finally {
        savedCrawlSubmitting = false;
        updateSavedCrawlButton();
    }
};
$('search-form').onsubmit=async event=>{event.preventDefault();const result=await action(()=>api('/searches',{tags:$('tags').value.trim(),ratings:selectedRatings(),batches:Number($('batches').value),source_ids:[...chosenSites]}),r=>`${r.jobs.length} new site searches queued; existing sites reused.${r.skipped?.length?' Skipped: '+r.skipped.map(s=>s.site+': '+s.reason).join('; '):''}`);if(result)await choose(result.collection_id?'g-'+result.collection_id:result.id)};
$('settings-toggle').onclick=()=>{$('default-path').value=state.settings.default_path||'';$('delay').value=state.settings.delay>0?Number((60/state.settings.delay).toPrecision(8)):0;$('settings').classList.toggle('hidden')};
$('close-settings').onclick=()=>$('settings').classList.add('hidden');
$('settings-form').onsubmit=async event=>{event.preventDefault();const result=await action(()=>api('/settings',{default_path:$('default-path').value,delay:Number($('delay').value)>0?60/Number($('delay').value):0}),'Settings saved.');if(result)$('settings').classList.add('hidden')};
$('resume').onclick=()=>action(()=>api(`${activePath()}/resume`,{batches:Number($('batches').value)}),r=>`${r.queued} site searches queued; ${r.skipped.length} exhausted, disabled or already running sites skipped.`);
$('refresh').onclick=()=>action(()=>api(`${activePath()}/resume`,{batches:Number($('batches').value),restart:true}),r=>`Queued newer-post checks for ${r.queued} sites.`);
$('download-selected').onclick=()=>queueDownloads(downloadableSelection());
$('remove-selected').onclick=removeSelectedPosts;
$('download-all').onclick=()=>queueDownloads();
$('select-page').onclick=()=>{for(const p of current)selected.set(p.record_id,canQueuePost(p));renderPosts();setBusyControls()};
async function removeSelectedPosts(){
  const ids=[...selected.keys()];
  if(removingSelected||!ids.length)return;
  const source=active;
  removingSelected=true;
  setBusyControls();
  try{
    const targets=new Set(ids);
    for(let start=0;start<ids.length;start+=20){
      const result=await api('/posts/removal-targets',{ids:ids.slice(start,start+20)});
      for(const id of result.ids)targets.add(id);
    }
    if(source!==active)return;
    const extra=targets.size-ids.length;
    const shared=extra?` This includes ${extra.toLocaleString()} additional post(s) linked through shared files.`:'';
    if(!window.confirm(`Skip ${targets.size.toLocaleString()} post(s) across all saved results and delete their downloaded files?${shared}`))return;
    for(const id of targets)if(!selected.has(id))selected.set(id,false);
    await removePosts([...targets]);
  }catch(e){toast(e.message,true)}
  finally{
    removingSelected=false;
    setBusyControls();
  }
}
async function removePosts(ids){
  const removed=new Set();
  let deletedFiles=0;
  let error;
  try{
    for(let start=0;start<ids.length;start+=20){
      const result=await api('/posts/remove-selected',{ids:ids.slice(start,start+20)},{timeout:120000});
      for(const id of result.removed){removed.add(id);selected.delete(id)}
      deletedFiles+=result.deleted_files;
      if(result.error)throw Error(result.error);
    }
  }catch(e){error=e.message}
  finally{
    current=current.filter(post=>!removed.has(post.record_id));
    renderPosts();
    totalCache={key:'',data:null};
    invalidateDownloadResultCount();
    renderKey='';
    failedBrowseSelection=null;
    await refresh({fresh:true});
    refreshFailures(true).catch(e=>toast(e.message,true));
  }
  toast(`Removed ${removed.size.toLocaleString()} of ${ids.length.toLocaleString()} post(s). Deleted ${deletedFiles.toLocaleString()} file(s).${error?` ${error}`:''}`,!!error);
}
function retryMessage(r){const count=r.skippedCount??r.skipped.length;return `${r.retried} task(s) queued to resume.`+(count?` ${count} unchanged. ${r.skipped[0].reason}`:'')}

async function runQueueAction(id, message) {
    if (queueActionRunning) return;
    queueActionRunning = true;
    for (const name of queueActionButtons) $(name).disabled = true;
    const button = $(id);
    const label = button.textContent;
    const result = {cleared:0, changed:0, retried:0, cancelled_bulk:0, skippedCount:0, skipped:[]};
    let cursor = null;
    try {
        button.textContent = `${label}…`;
        do {
            const batch = await api(`/jobs/${id}?batch=1`, {cursor}, {timeout:60000});
            for (const field of ['cleared', 'changed', 'retried', 'cancelled_bulk']) result[field] += batch[field] || 0;
            if (batch.skipped?.length) {
                result.skippedCount += batch.skipped.length;
                if (!result.skipped.length) result.skipped.push(batch.skipped[0]);
            }
            cursor = batch.cursor;
            const changed = result.cleared + result.changed + result.retried;
            if (cursor) button.textContent = `${label} (${changed.toLocaleString()})…`;
        } while (cursor);
        toast(message(result));
    } catch (error) {
        const changed = result.cleared + result.changed + result.retried;
        toast(`${error.message} Earlier batches committed changes to ${changed.toLocaleString()} tasks.`, true);
    } finally {
        button.textContent = label;
        queueActionRunning = false;
        renderActivityTotals();
        refreshActivity();
    }
}
async function skipPost(recordId){
  if(!window.confirm('Skip this post and all posts linked through shared files across saved searches, and permanently delete their downloaded files?'))return;
  try{
    const result=await api(`/posts/${recordId}/skip`,{},{timeout:120000});
    for(const id of result.removed)selected.delete(id);
    const stopped=result.stopping_downloads?` Requested stop for ${result.stopping_downloads.toLocaleString()} active download(s).`:'';
    toast(`Skipped ${result.removed.length.toLocaleString()} post(s), removed ${result.removed_results.toLocaleString()} saved result(s), and cleared ${result.cleared_downloads.toLocaleString()} download(s). Deleted ${result.deleted_files.toLocaleString()} file(s).${stopped}${result.error?` ${result.error}`:''}`,!!result.error);
    refreshSites();
    await refresh({fresh:true});
    await refreshFailures(true);
  }catch(e){toast(e.message,true)}
}
$('retry-failed').onclick=()=>runQueueAction('retry-failed',retryMessage);
$('restart-stopped').onclick=()=>runQueueAction('restart-stopped',retryMessage);
$('clear-errors').onclick=()=>runQueueAction('clear-errors',r=>`${r.cleared} failed or stopped tasks cleared from activity.`);
$('clear-completed').onclick=()=>runQueueAction('clear-completed',r=>`${r.cleared} completed tasks cleared from activity.`);
$('clear-queue').onclick=()=>runQueueAction('clear-queue',r=>`${r.cleared} pending tasks removed.${r.cancelled_bulk?` ${r.cancelled_bulk} bulk requests cancelled.`:''} Running tasks will finish.`);
$('stop-downloads').onclick=()=>runQueueAction('stop-downloads',r=>`Stop requested for ${r.changed.toLocaleString()} downloads.${r.cancelled_bulk?` ${r.cancelled_bulk} bulk requests cancelled.`:''}`);
try{$('previews').checked=localStorage.getItem('show-previews')!=='false'}catch{$('previews').checked=true}
$('previews').onchange=()=>{try{localStorage.setItem('show-previews',String($('previews').checked))}catch{}renderPosts()};
let filterTimer;$('filter').oninput=()=>{clearTimeout(filterTimer);filterTimer=setTimeout(()=>{page=1;loadPosts().catch(e=>toast(e.message,true))},350)};
$('download-filter').onchange=()=>{
  clearTimeout(filterTimer);
  page=1;
  selected.clear();
  loadPosts().catch(e=>toast(e.message,true));
};
$('previous').onclick=()=>{page=Math.max(1,page-1);loadPosts({scrollTop:true}).catch(e=>toast(e.message,true))};$('next').onclick=()=>{page=totalKnown?Math.min(totalPages,page+1):page+1;loadPosts({scrollTop:true}).catch(e=>toast(e.message,true))};
async function queueDownloads(ids) {
    const result = await action(() => api(`${activePath()}/download`, ids === undefined ? {} : {ids}), response => {
        if (response.bulk_download_id) {
            return response.reused ? 'This collection is already queueing. See Activity.' : 'Bulk download request accepted. See Activity for progress.';
        }
        return `${response.queued} downloads queued; ${response.linked || 0} already saved posts linked.`;
    });
    if (result?.bulk_download_id) $('activity-details').open = true;
    if (result && ids !== undefined) await refreshVisiblePostStatus().catch(error => toast(error.message, true));
}
async function deleteSearch(id){const result=await action(()=>api(`${activePath(id)}/delete`,{}));if(!result)return;toast('Database purge started. Posts and file records still used by other searches are kept. Downloaded files on disk are kept.');}
try{$('activity-details').open=localStorage.getItem('activity-expanded')==='true'}catch{}
$('activity-details').ontoggle=()=>{const open=$('activity-details').open;try{localStorage.setItem('activity-expanded',String(open))}catch{}if(open)refreshActivity()};
try{const stored=Number(localStorage.getItem('results-per-page'));if(Number.isInteger(stored)&&stored>=1&&stored<=500)perPage=stored}catch{}
try{const stored=localStorage.getItem('results-sort');if([...$('result-sort').options].some(o=>o.value===stored))resultSort=stored}catch{}
$('result-sort').value=resultSort;
$('result-sort').onchange=()=>{resultSort=$('result-sort').value;page=1;selected.clear();try{localStorage.setItem('results-sort',resultSort)}catch{}loadPosts({scrollTop:true}).catch(e=>toast(e.message,true))};
$('per-page').value=perPage;
$('per-page').onchange=()=>{if(!$('per-page').reportValidity())return;perPage=Number($('per-page').value);page=1;try{localStorage.setItem('results-per-page',String(perPage))}catch{}loadPosts().catch(e=>toast(e.message,true))};
let pageSizeTimer;$('per-page').oninput=()=>{clearTimeout(pageSizeTimer);pageSizeTimer=setTimeout(()=>$('per-page').onchange(),400)};
$('browse-form').onsubmit=event=>{event.preventDefault();clearTimeout(pageSizeTimer);perPage=Number($('per-page').value);try{localStorage.setItem('results-per-page',String(perPage))}catch{}page=Number($('page-number').value);if(downloadFilter()!=='all')invalidateDownloadResultCount();loadPosts({scrollTop:true}).catch(e=>toast(e.message,true))};

let chosenSites=new Set(),sitePickerKey='',editingSite=null;
let eligibleSites=new Set();
try{$('search-sites').open=localStorage.getItem('search-sites-expanded')==='true'}catch{}
$('search-sites').ontoggle=()=>{try{localStorage.setItem('search-sites-expanded',String($('search-sites').open))}catch{}};
function rememberSites(){$('site-count').textContent=`${chosenSites.size} selected`}
function selectedRatings(){return [...$('rating').querySelectorAll('input:checked')].map(i=>i.value)}
function supportsRating(site){const ratings=selectedRatings();return ratings.includes('any')||ratings.some(r=>(site.rating_groups||[]).includes(r)&&!(site.access?.nsfw==='Not offered'&&r!=='sfw'))}
function canSelectSite(site){return site.enabled&&!site.needs_setup&&!site.needs_credentials&&supportsRating(site)}
$('rating').onchange=event=>{const boxes=[...$('rating').querySelectorAll('input')];if(event.target.checked){for(const box of boxes)if(event.target.value==='any'||box.value==='any')box.checked=box===event.target}if(!boxes.some(b=>b.checked))boxes.find(b=>b.value==='any').checked=true;sitePickerKey='';renderSitePicker()};
function renderSitePicker(){const key=JSON.stringify([state.sources,selectedRatings()]);if(key===sitePickerKey)return;sitePickerKey=key;const eligible=new Set(state.sources.filter(canSelectSite).map(s=>s.id));for(const id of eligible)if(!eligibleSites.has(id))chosenSites.add(id);for(const id of chosenSites)if(!eligible.has(id))chosenSites.delete(id);eligibleSites=eligible;const root=$('site-picker');root.replaceChildren();for(const site of state.sources){const unavailable=!canSelectSite(site);if(unavailable)chosenSites.delete(site.id);const label=el('label',undefined,'site-option'+(unavailable?' unavailable':'')),box=el('input'),text=el('span',site.name),status=site.config_error|| (site.needs_setup?'Needs setup':site.needs_credentials?'Needs credentials':!site.enabled?'Disabled':!supportsRating(site)?'Selected rating not supported':site.last_test?.ok===false?'Connection failed':site.api_label);box.type='checkbox';box.checked=chosenSites.has(site.id);box.disabled=unavailable;box.onchange=()=>{box.checked?chosenSites.add(site.id):chosenSites.delete(site.id);rememberSites()};text.append(el('small',status),el('small','Access: '+(site.access?.label||'Unverified')));label.title=site.access?.detail||'';label.append(box,text);root.append(label)}rememberSites();const select=$('site-edit-select'),previous=select.value;select.replaceChildren();for(const site of state.sources){const option=el('option',site.name);option.value=site.id;select.append(option)}if(previous&&state.sources.some(s=>String(s.id)===previous))select.value=previous}
$('sites-select-all').onclick=()=>{chosenSites=new Set(state.sources.filter(canSelectSite).map(s=>s.id));sitePickerKey='';renderSitePicker()};
$('sites-clear').onclick=()=>{chosenSites.clear();sitePickerKey='refresh';renderSitePicker()};
const profileFields=[['name','Site name'],['url','Website URL'],['api','API software','adapter'],['download_subdir','Site download folder (blank uses hostname)'],['username','Username / user ID','password'],['api_key','API key / access token (blank keeps saved)','password'],['cookie','Session cookie (optional; blank keeps saved)','password'],['min_delay','API requests per minute (0 = no manual limit)','number'],['download_interval','File requests per minute (0 = use default)','number'],['enabled','Enable site','checkbox'],['requires_credentials','Require credentials before searching','checkbox'],['clear_credentials','Remove saved credentials','checkbox']];
const advancedFields=[['api_url','API origin (defaults to website)'],['api_path','Custom API path'],['post_path','Post link prefix'],['user_agent','User agent'],['auth_mode','Authentication','auth'],['api_key_name','API key parameter / header'],['response_path','JSON results path (e.g. data.posts)'],['mapping','JSON field mapping','json'],['extra_params','Extra query parameters (JSON object)','json'],['query_param','Custom JSON query parameter'],['page_param','Custom JSON page parameter'],['limit_param','Custom JSON limit parameter'],['page_base','Custom JSON first page','number']];
function renderSiteFields(site,prefix,mainId,advancedId){for(const [root,fields] of [[$(mainId),profileFields],[$(advancedId),advancedFields]]){root.replaceChildren();for(const [key,title,type] of fields){const label=el('label',title),input=el(type==='adapter'||type==='auth'?'select':type==='json'?'textarea':'input');input.id=prefix+key;input.name=key;if(type==='adapter'||type==='auth'){for(const [value,text] of Object.entries(type==='adapter'?state.adapters:{auto:'Adapter default',none:'None',basic:'HTTP Basic',bearer:'Bearer token',token:'Szurubooru token',query:'Query parameter',header:'Header'})){const option=el('option',text);option.value=value;input.append(option)}}else if(type!=='json')input.type=type||'text';if(type==='checkbox')input.checked=!!site[key];else if(type==='password'){input.value='';input.autocomplete='off';input.placeholder=key==='cookie'?(site.has_cookie?'Saved':'Optional'):site.has_credentials?'Saved (leave blank to keep)':'Optional'}else input.value=type==='json'?JSON.stringify(site[key]||{},null,2):['min_delay','download_interval'].includes(key)?(site[key]>0?Number((60/site[key]).toPrecision(8)):0):Array.isArray(site[key])?site[key].join(', '):site[key]??'';if(['name','url'].includes(key))input.required=true;if(type==='number'){input.min='0';input.max=['min_delay','download_interval'].includes(key)?'60000':'60';input.step='any'}label.append(input);root.append(label)}}}
function renderSiteForm(site,prefix,mainId,advancedId){
  renderSiteFields(site,prefix,mainId,advancedId);
  const label=el('label','E-Shuushuu query aliases (saved query to tag IDs)');
  const input=el('textarea');
  input.id=prefix+'query_aliases';
  input.placeholder='{"saved query":"123,456"}';
  input.value=JSON.stringify(site.query_aliases||{},null,2);
  label.append(input);
  $(advancedId).append(label);
  const resetLabel=el('label','Reset crawl positions for changed aliases (keep saved posts)');
  const reset=el('input');
  reset.type='checkbox';
  reset.id=prefix+'reset_alias_crawl_positions';
  resetLabel.prepend(reset);
  if(site.id)$(advancedId).append(resetLabel);
  const adapter=$(prefix+'api');
  const showAliases=()=>{
    const hidden=adapter.value!=='eshuushuu';
    label.classList.toggle('hidden',hidden);
    resetLabel.classList.toggle('hidden',hidden);
  };
  adapter.addEventListener('change',showAliases);
  showAliases();
}
function editSite(id){editingSite=id;$('site-add-panel').classList.add('hidden');$('site-edit-panel').classList.remove('hidden');const site=state.sources.find(s=>s.id===id)||{name:'',url:'',api:'moebooru',enabled:true,min_delay:2,download_interval:0,auth_mode:'auto',api_key_name:'api_key',query_param:'q',page_param:'page',limit_param:'limit',page_base:1};renderSiteForm(site,'profile-','site-fields','site-advanced');$('site-access').classList.toggle('access-confirmed',site.last_test?.nsfw_available===true||site.access?.nsfw==='Not offered');$('site-access').replaceChildren(el('strong','NSFW access: '+(site.last_test?.nsfw_available===true?'Available · metadata verified':site.access?.nsfw||'Unverified')),el('br'),el('span',site.last_test?.nsfw_available===true?'NSFW metadata and an original URL are accessible with the saved settings. Individual posts may still require additional account permissions.':site.access?.detail||'Check this site’s published API and account requirements.'));if(site.access?.reference){const ref=el('a',' Site documentation ↗');ref.href=site.access.reference;ref.target='_blank';ref.rel='noopener noreferrer';$('site-access').append(ref)}$('site-notes').textContent=site.notes||'For custom JSON APIs, map standard fields (id, file_url, preview_url, tags, rating, width, height, file_size, md5) to response field paths. API keys belong in credential fields, not query parameters.';$('site-test').disabled=!id;$('site-remove').disabled=!id;$('site-test-result').textContent=site.last_test?.message||''}
function addSite(){editingSite=null;$('site-edit-panel').classList.add('hidden');$('site-add-panel').classList.remove('hidden');renderSiteForm({name:'',url:'',api:'moebooru',enabled:true,min_delay:2,download_interval:0,auth_mode:'auto',api_key_name:'api_key',query_param:'q',page_param:'page',limit_param:'limit',page_base:1},'add-profile-','site-add-fields','site-add-advanced');$('add-profile-name').focus()}
function collectSiteForm(prefix){
  const body={};
  for(const [key,,type] of [...profileFields,...advancedFields]){
    const input=$(prefix+key);
    body[key]=type==='checkbox'?input.checked:type==='json'?JSON.parse(input.value||'{}'):type==='number'?(['min_delay','download_interval'].includes(key)?(Number(input.value)>0?60/Number(input.value):0):Number(input.value)):input.value.trim();
  }
  if(body.api==='eshuushuu'){
    body.query_aliases=JSON.parse($(prefix+'query_aliases').value||'{}');
    body.reset_alias_crawl_positions=!!$(prefix+'reset_alias_crawl_positions')?.checked;
  }
  return body;
}

$('sites-toggle').onclick=()=>{$('sites-panel').classList.toggle('hidden');if(!$('sites-panel').classList.contains('hidden'))editSite(Number($('site-edit-select').value));};
$('sites-close').onclick=()=>$('sites-panel').classList.add('hidden');
$('site-edit-select').onchange=()=>editSite(Number($('site-edit-select').value));
$('site-add').onclick=addSite;
$('site-add-cancel').onclick=()=>editSite(Number($('site-edit-select').value));
$('site-form').onsubmit=async event=>{
  event.preventDefault();
  if(!editingSite){toast('Choose a saved site to edit.',true);return}
  try{
    const result=await api('/sources/'+editingSite,collectSiteForm('profile-'));
    await refresh();
    $('site-edit-select').value=result.id;
    editSite(result.id);
    const reset=result.reset_alias_crawl_positions;
    toast(reset?reset+' crawl positions reset. Resume the affected searches to crawl from the beginning.':'Site changes saved.');
  }catch(e){toast(e.message,true)}
};
$('site-add-form').onsubmit=async event=>{event.preventDefault();try{const body=collectSiteForm('add-profile-');const result=await api('/sources',body);await refresh();$('site-edit-select').value=result.id;editSite(result.id);toast('New site created.')}catch(e){toast(e.message,true)}};
$('site-remove').onclick=async()=>{const id=editingSite;if(!id)return;const result=await action(()=>api(`/sources/${id}/remove`,{}));if(!result)return;chosenSites.delete(id);const first=state.sources[0];$('site-edit-select').value=first?.id||'';editSite(first?.id||null);toast('Site removed from active use. Historical searches, posts, and file records remain. Operational settings and credentials were removed.')} ;
$('site-test').onclick=async()=>{const button=$('site-test');button.disabled=true;$('site-test-result').textContent='Checking saved connection…';try{const result=await api(`/sources/${editingSite}/test`,{});$('site-test-result').textContent=result.message;await refresh();editSite(editingSite)}catch(e){$('site-test-result').textContent=e.message}finally{button.disabled=false}};
let failurePage=1,failurePages=1,failureKey='',failureRequest=0;
async function exportFailures(){const button=$('export-failures');button.disabled=true;try{const data=await api(`/jobs/failures?all=1&kind=${$('failure-kind').value}`);const blob=new Blob([JSON.stringify(data.failures,null,2)],{type:'application/json'}),url=URL.createObjectURL(blob),link=el('a');link.href=url;link.download=`booru-failures-${new Date().toISOString().slice(0,10)}.json`;link.click();URL.revokeObjectURL(url);toast(`Exported ${data.total.toLocaleString()} failures.`)}catch(e){toast(e.message,true)}finally{button.disabled=false}}
$('export-failures').onclick=exportFailures;
async function refreshFailures(force=false){const kind=$('failure-kind').value;const key=JSON.stringify([kind,state.activity_by_kind?.download.error,state.activity_by_kind?.crawl.error,state.download_revision,failurePage]);if(!force&&key===failureKey)return;failureKey=key;const request=++failureRequest;try{const data=await api(`/jobs/failures?page=${failurePage}&per_page=20&kind=${kind}`);if(request!==failureRequest)return;failurePage=data.page;failurePages=data.total_pages;$('failure-total').textContent=`(${data.total.toLocaleString()})`;$('failures-page').textContent=`Page ${failurePage} of ${failurePages}`;$('failures-previous').disabled=failurePage<=1;$('failures-next').disabled=failurePage>=failurePages;const root=$('failure-list'),scroll=root.scrollTop;root.replaceChildren();if(!data.failures.length)root.append(el('p','No failures.','muted'));for(const job of data.failures){const row=el('div',undefined,'job'),details=el('div',undefined,'details');details.append(el('strong',`${job.site_name} · ${job.kind==='crawl'?'Search':'Download'} #${job.id}`),el('small',job.tags),el('small',job.message||'Failed'));if(job.post_url){const link=el('a',`Open post #${job.post_id} ↗`);link.href=job.post_url;link.target='_blank';link.rel='noopener noreferrer';details.append(link)}const retry=el('button','Retry');retry.setAttribute('aria-label',`Retry failure ${job.id}`);retry.onclick=async()=>{retry.disabled=true;await action(()=>api(`/jobs/${job.id}/retry`,{}),retryMessage);await refreshFailures(true)};const clear=el('button','Clear');clear.setAttribute('aria-label',`Clear failure ${job.id}`);clear.onclick=async()=>{clear.disabled=true;await action(()=>api(`/jobs/${job.id}/clear-error`,{}));await refreshFailures(true)};row.append(details,retry,clear);if(job.kind==='download'&&job.post_record_id){const skip=el('button','Skip post');skip.setAttribute('aria-label',`Skip post from failure ${job.id}`);skip.onclick=()=>skipPost(job.post_record_id);row.append(skip)}root.append(row)}root.scrollTop=scroll}catch(e){failureKey='';throw e}}
$('failure-kind').onchange=()=>{failurePage=1;$('failure-list').scrollTop=0;refreshFailures(true).catch(e=>toast(e.message,true))};
$('failures-previous').onclick=()=>{failurePage=Math.max(1,failurePage-1);$('failure-list').scrollTop=0;refreshFailures(true).catch(e=>toast(e.message,true))};
$('failures-next').onclick=()=>{failurePage=Math.min(failurePages,failurePage+1);$('failure-list').scrollTop=0;refreshFailures(true).catch(e=>toast(e.message,true))};
async function pollState(){await refresh();setTimeout(pollState,3500)}
let activitySummaryPending;
function refreshActivitySummary() {
    if (activitySummaryPending) return activitySummaryPending;
    activitySummaryPending = (async () => {
        const status = $('activity-status');
        try {
            Object.assign(state, await api('/activity/summary'));
            renderActivityTotals();
            if (state.activity_counts_failed) {
                status.textContent = state.activity_counted_at ? 'Showing previous totals. Retrying…' : 'Activity totals unavailable. Retrying…';
            } else {
                status.textContent = state.activity_counted_at ? '' : 'Counting activity…';
            }
            if (state.activity_by_kind && $('activity-details').open) refreshFailures().catch(() => {$('failure-total').textContent='(unavailable)'});
        } catch (error) {
            status.textContent = state.activity_counted_at ? 'Showing previous totals. Retrying…' : 'Activity update failed. Retrying…';
        }
    })().finally(() => { activitySummaryPending = null; });
    return activitySummaryPending;
}

let activityRequest;
async function refreshActivityRecords(){
 const path=`/activity?records=1&download_page=${activityPage.download}&crawl_page=${activityPage.crawl}`;
 if(activityRequest?.path===path)return activityRequest.pending;
 activityRequest?.controller.abort();
 const request={path,controller:new AbortController()};
 activityRequest=request;
 request.pending=(async()=>{
  try{
   const data=await api(path,undefined,{signal:request.controller.signal});
   if(activityRequest!==request)return;
   if(data.activity_pages){Object.assign(state,data);renderJobs()}
  }catch(error){
   if(activityRequest===request&&!state.activity_pages){
    for(const kind of activityKinds)$(kind+'-jobs').textContent='Job list unavailable. Retrying…';
   }
  }finally{
   if(activityRequest===request)activityRequest=null;
  }
 })();
 return request.pending;
}

function refreshActivity() {
    return Promise.all([refreshActivitySummary(), refreshActivityRecords()]);
}

for(const kind of activityKinds){
 for(const [direction,step] of [['previous',-1],['next',1]]){
  $(kind+'-queue-'+direction).onclick=()=>{
   const paging=state.activity_pages[kind];
   activityPage[kind]=Math.min(paging.total_pages,Math.max(1,activityPage[kind]+step));
   $(kind+'-jobs').scrollTop=0;
   refreshActivityRecords();
  };
 }
}

let visibleActivityPending;
let visibleActivityAt = 0;
async function pollActivity(){
 if(!pageLoading&&current.length&&!visibleActivityPending&&Date.now()>=visibleActivityAt){
  visibleActivityAt=Date.now()+10000;
  visibleActivityPending=refreshVisiblePostStatus().catch(()=>{}).finally(()=>{visibleActivityPending=null});
 }
 if($('activity-details').open)refreshActivityRecords();
 await refreshActivitySummary();
 setTimeout(pollActivity,3500);
}
let sitesPending=null;
function refreshSites(){
 if(sitesPending)return sitesPending;
 sitesPending=(async()=>{
  try{Object.assign(state,await api('/sites'));renderSitePicker();renderSavedCrawlSites()}
  catch(error){$('site-count').textContent='Sites unavailable';const root=$('site-picker');root.replaceChildren(el('p','Could not load sites. Your saved searches remain available.','muted'));const retry=el('button','Retry loading sites');retry.type='button';retry.onclick=()=>refreshSites();root.append(retry)}
 })().finally(()=>{sitesPending=null});return sitesPending;
}
async function refreshStorage(){
 try{const result=await api('/storage',undefined,{timeout:10000});state.settings.root_available=result.root_available;
 $('mount-status').textContent=result.root_available?'Download mount is available. Saving a folder checks that it is writable.':'Download mount is unavailable.'}
 catch(error){$('mount-status').textContent='Storage check unavailable. Saved searches can still be browsed.'}
}
$('check-collection-downloads').onclick=checkCollectionDownloads;
pollState();pollActivity();refreshSites();refreshStorage();
