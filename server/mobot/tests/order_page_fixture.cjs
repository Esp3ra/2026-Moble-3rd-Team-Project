// Test-only DOM and deferred API harness for the production order script.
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
 const defaults={company:'A',phone:'010-0000-0000',address:'대전광역시 테스트 주소',payment_method:'card',head:'H1',left:'L1',right:'R1'};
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
  crypto:{randomUUID:()=>`00000000-0000-4000-8000-${String(++uuid).padStart(12,'0')}`},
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


module.exports={page,flush,stock,response};

// Produce actual frontend POST payloads for replay against the real isolated API.
if(require.main===module)(async()=>{
 const result={};
 for(const sendB of [false,true]){
  const p=await page();p.open('A');p.submit.fire('click');
  p.posts[0].reject(new Error('response lost'));await flush();p.dialog.close();
  p.open('B');
  if(sendB){p.submit.fire('click');p.posts[1].reject(new Error('response lost'));await flush();}
  p.dialog.close();p.open(sendB?'B':'A');p.submit.fire('click');
  result[sendB?'sendB':'previewOnly']=p.posts.map(post=>post.body);
 }
 process.stdout.write(JSON.stringify(result));
})().catch(error=>{console.error(error);process.exitCode=1;});
