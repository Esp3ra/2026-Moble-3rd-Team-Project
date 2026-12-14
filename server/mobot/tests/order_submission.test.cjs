// Deferred API responses exercise the production script without a server or DB.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {page,flush,stock,response}=require('./order_page_fixture.cjs');

test('previewing B without sending it preserves the last sent A body and ID',async()=>{
 const p=await page();p.open('A');p.submit.fire('click');
 p.posts[0].reject(new Error('response lost after server saved A'));await flush();
 p.dialog.close();p.open('B');p.dialog.close();assert.equal(p.posts.length,1);
 p.open('A');p.submit.fire('click');assert.deepEqual(p.posts[1].body,p.posts[0].body);
 await p.complete(1,'order-A');assert.equal(p.get('#lookup-order-id').value,'order-A');
});

for(const refreshFails of [false,true])test(`previous stock refresh ${refreshFails?'failure':'success'} cannot unlock order B`,async()=>{
 const p=await page();p.open('A');p.submit.fire('click');await p.complete(0,'order-A');
 assert.equal(p.submit.disabled,true);assert.equal(p.edit.disabled,false);
 p.backdrop();assert.equal(p.dialog.open,false);assert.equal(p.form.resetCount,1);
 p.open('B');p.submit.fire('click');
 if(refreshFails)p.catalogs[1].reject(new Error('old stock error'));
 else p.catalogs[1].resolve(response(stock));
 await flush();
 assert.equal(p.submit.disabled,true);assert.equal(p.get('#submission-status').textContent,'');
 p.backdrop();assert.equal(p.dialog.open,true);
 assert.equal(p.posts[1].body.company,'B');
 await p.complete(1,'order-B');
 assert.match(p.get('#submission-status').textContent,/order-B/);
 p.backdrop();assert.equal(p.dialog.open,false);assert.equal(p.form.resetCount,2);
 assert.equal(p.get('#lookup-order-id').value,'order-B');
});

test('pending POST blocks Esc, edit form submission, backdrop and duplicate submission',async()=>{
 const p=await page();p.open('A');p.submit.fire('click');
 assert.equal(p.dialog.fire('cancel').event.defaultPrevented,true);
 assert.equal(p.edit.disabled,true);
 assert.equal(p.get('form').fire('submit').event.defaultPrevented,true);
 p.backdrop();assert.equal(p.dialog.open,true);
 p.submit.fire('click');p.form.fire('submit');assert.equal(p.posts.length,1);
 assert.equal(p.form.resetCount,0);
 await p.complete(0,'order-A');
 assert.match(p.get('#submission-status').textContent,/order-A/);
 assert.equal(p.dialog.fire('cancel').event.defaultPrevented,false);
 assert.equal(p.get('form').fire('submit').event.defaultPrevented,false);
 p.dialog.close();assert.equal(p.form.resetCount,1);
 p.open('B');assert.equal(p.get('#submission-status').textContent,'');assert.equal(p.submit.disabled,false);
});

test('uncertain failure retains request ID and input for retry; success resets only on close',async()=>{
 const p=await page();p.open('A');p.submit.fire('click');
 p.posts[0].reject(new Error('connection lost'));await flush();
 assert.equal(p.submit.disabled,false);assert.equal(p.edit.disabled,false);assert.equal(p.form.resetCount,0);
 assert.match(p.get('#submission-status').textContent,/connection lost/);
 p.dialog.close();assert.equal(p.form.resetCount,0);
 p.open('A');p.submit.fire('click');assert.deepEqual(p.posts[1].body,p.posts[0].body);
 await p.complete(1,'order-A');p.submit.fire('click');assert.equal(p.posts.length,2);
 assert.equal(p.form.resetCount,0);p.backdrop();assert.equal(p.form.resetCount,1);
 assert.equal(p.get('#lookup-order-id').value,'order-A');
});

test('inside click stays open and idle backdrop closes without clearing inputs',async()=>{
 const p=await page();p.open('A');
 p.dialog.fire('click',{clientX:100,clientY:200});assert.equal(p.dialog.open,true);
 p.backdrop();assert.equal(p.dialog.open,false);assert.equal(p.form.resetCount,0);
});

for(const failure of ['network','503'])test(`retry keeps confirmed body and ID after selected head is disabled (${failure})`,async()=>{
 const p=await page();p.open('A');p.submit.fire('click');await p.complete(0,'order-A');p.backdrop();
 p.open('B');p.submit.fire('click');
 p.catalogs[1].resolve(response({...stock,heads:[{id:'H1',available_units:0}]}));await flush();
 assert.equal(p.radios[0].disabled,true);
 if(failure==='network')p.posts[1].reject(new Error('connection lost'));
 else p.posts[1].resolve(response({message:'unavailable'},false));
 await flush();p.submit.fire('click');
 assert.deepEqual(p.posts[2].body,p.posts[1].body);
 assert.equal(p.posts[2].body.spec.target_head_id,'H1');
 await p.complete(2,'order-B');assert.equal(p.get('#lookup-order-id').value,'order-B');
});

test('editing confirmed order after failure creates a new body and request ID',async()=>{
 const p=await page();p.open('A');p.submit.fire('click');p.posts[0].reject(new Error('connection lost'));await flush();
 p.dialog.close();p.open('B');p.submit.fire('click');
 assert.equal(p.posts[1].body.company,'B');
 assert.notEqual(p.posts[1].body.request_id,p.posts[0].body.request_id);
});

for(const olderFails of [false,true])test(`old stock ${olderFails?'503':'success'} cannot replace newer stock or block filled order C`,async()=>{
 const p=await page();p.open('A');p.submit.fire('click');await p.complete(0,'order-A');p.backdrop();
 p.open('B');p.submit.fire('click');await p.complete(1,'order-B');p.backdrop();
 p.catalogs[2].resolve(response(stock));await flush();p.fill('C');
 assert.equal(p.get('.review').disabled,false);
 if(olderFails)p.catalogs[1].resolve(response({message:'old 503'},false));
 else p.catalogs[1].resolve(response({...stock,heads:[{id:'H1',available_units:0}]}));
 await flush();
 assert.equal(p.get('.review').disabled,false);assert.equal(p.radios[0].disabled,false);
 assert.match(p.radios[0].stockLabel.textContent,/100/);assert.equal(p.get('#catalog-status').textContent,'');
 p.form.fire('submit');assert.equal(p.dialog.open,true);p.submit.fire('click');
 assert.equal(p.posts[2].body.company,'C');assert.equal(p.posts[2].body.spec.target_head_id,'H1');
});

test('latest stock failure is visible and retry recovers without clearing order C or order number B',async()=>{
 const p=await page();p.open('A');p.submit.fire('click');await p.complete(0,'order-A');p.backdrop();
 p.open('B');p.submit.fire('click');await p.complete(1,'order-B');p.backdrop();p.fill('C');
 p.catalogs[2].resolve(response({message:'latest 503'},false));await flush();
 assert.equal(p.get('.review').disabled,true);assert.match(p.get('#catalog-status').textContent,/latest 503/);
 assert.equal(p.get('#retry-catalog').hidden,false);assert.equal(p.get('#lookup-order-id').value,'order-B');
 assert.match(p.get('#submission-status').textContent,/order-B/);
 // Even an older successful stock response cannot clear the latest error.
 p.catalogs[1].resolve(response(stock));await flush();assert.equal(p.get('.review').disabled,true);
 p.get('#retry-catalog').fire('click');assert.equal(p.get('#retry-catalog').disabled,true);
 p.catalogs[3].resolve(response(stock));await flush();
 assert.equal(p.get('#retry-catalog').hidden,true);assert.equal(p.get('#catalog-status').textContent,'');
 assert.equal(p.get('.review').disabled,false);assert.equal(p.get('#lookup-order-id').value,'order-B');
 assert.equal(p.form.resetCount,2);p.form.fire('submit');p.submit.fire('click');assert.equal(p.posts[2].body.company,'C');
});
