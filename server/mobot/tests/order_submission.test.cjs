// Deferred API responses exercise the production script without a server or DB.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../static/order.js'),'utf8');
const flush=()=>new Promise(resolve=>setImmediate(resolve));
const stock={body_available:true,heads:[{id:'H1',available_units:100}],arms:[{left_code:'L1',right_code:'R1',shared_units:100}]};
const response=(data,ok=true)=>({ok,json:async()=>data});

class Element {
 constructor(){this.handlers={};this.disabled=false;this.textContent='';this.value='';}
 addEventListener(name,handler){(this.handlers[name]??=[]).push(handler);}
 fire(name,properties={}){
  const event={target:this,defaultPrevented:false,preventDefault(){this.defaultPrevented=true;},...properties};
  const done=Promise.all((this.handlers[name]||[]).map(handler=>handler(event)));
  return {event,done};
 }
 setAttribute(){}
 querySelector(){return new Element();}
 replaceChildren(){}
 append(){}
 getBoundingClientRect(){return {left:20,right:280,top:100,bottom:600};}
 showModal(){this.open=true;}
 close(){this.open=false;this.fire('close');}
}

async function page(){
 const elements=new Map();
 const get=selector=>{if(!elements.has(selector))elements.set(selector,new Element());return elements.get(selector);};
 const form=get('#configuration'),dialog=get('#summary-dialog'),submit=get('#submit-order'),edit=get('.dialog-edit');
 const defaults={company:'A',phone:'010-0000-0000',address:'테스트 주소',payment_method:'card',head:'H1',left:'L1',right:'R1'};
 let values={...defaults};
 const slots=['head','left','right'];
 const radios=slots.map(key=>{const input=new Element();input.value=values[key];input.dataset={symbol:key};input.stockLabel=new Element();input.parentElement={querySelector:()=>input.stockLabel};return input;});
 form.querySelector=selector=>{
  const match=selector.match(/input\[name="(\w+)"\]:checked/);
  return match ? (values[match[1]]?radios[slots.indexOf(match[1])]:null) : get(selector);
 };
 form.querySelectorAll=()=>radios;
 form.reportValidity=()=>true;
 form.resetCount=0;
 form.reset=()=>{form.resetCount++;values={};};
 dialog.querySelector=selector=>get(selector);
 const posts=[],catalogs=[];
 let uuid=0;
 vm.runInNewContext(source,{
  document:{querySelector:get,createElement:()=>new Element()},
  FormData:class {
   constructor(){this.entries=Object.entries(values).filter(([key])=>!slots.includes(key)||!radios[slots.indexOf(key)].disabled);}
   get(key){return this.entries.find(([name])=>name===key)?.[1]??null;}
   [Symbol.iterator](){return this.entries[Symbol.iterator]();}
  },
  crypto:{randomUUID:()=>`request-${++uuid}`},
  fetch:(url,options)=>{
   if(url==='/api/v1/catalog'&&catalogs.length===0){catalogs.push(null);return Promise.resolve(response(stock));}
   return new Promise((resolve,reject)=>{
    if(url==='/api/v1/catalog')catalogs.push({resolve,reject});
    else posts.push({body:JSON.parse(options.body),resolve,reject});
   });
  }
 });
 await flush();
 return {form,dialog,submit,edit,posts,catalogs,get,radios,
  fill(company){values={...defaults,company};form.fire('change');},
  open(company){this.fill(company);form.fire('submit');},
  backdrop(){dialog.fire('click',{clientX:5,clientY:5});},
  complete(index,id){posts[index].resolve(response({order_id:id,target_station:4}));return flush();}
 };
}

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
