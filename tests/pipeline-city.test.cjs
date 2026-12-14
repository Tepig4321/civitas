// Run the multistate editor and its actual worker code, not the separate web/ app.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const {gzipSync} = require('node:zlib');
const page = fs.readFileSync(path.join(__dirname, '../pipeline/build_all.py'), 'utf8');
const scripts = [...page.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/g)].map(m => m[1]);
const script = marker => scripts.find(s => s.includes(marker));

function fixture({failure=false, legacy=false}={}) {
  const manifest = {parents:{'A|1':0,'B|2':0},shards:['base.gz']};
  if (!legacy) manifest.cityCuts = {
    whole:{Town:['A|1']}, mixed:{Town:['B|2']}, files:['edge.gz'], parents:{'B|2':0}
  };
  const parts = ['77:town','77:outside','78'].map((id,i)=>({
    id,blockId:i<2?'77':undefined,city:i===0?'Town':null,w:i<2?1:2,v:i<2?1:2,a:1,
    p:[[[[i,0],[i+1,0],[i+1,1],[i,1],[i,0]]]]
  }));
  const fetch = async url => {
    if (url.endsWith('manifest.json')) return Response.json(manifest);
    if (url==='library') return new Response('');
    if (failure || !url.endsWith('/edge.gz')) return new Response('',{status:404});
    return new Response(gzipSync(JSON.stringify({parents:{'B|2':parts}})));
  };
  class Worker {
    constructor(){
      this.self = {postMessage:data=>this.onmessage({data})};
      vm.runInNewContext(script('function mergeInParts'),{
        self:this.self,fetch,Response,DecompressionStream,setTimeout,
        CivitasUnion:{robustUnion:groups=>({polygons:groups.flat()})}
      });
    }
    postMessage(data){this.self.onmessage({data});}
  }
  const status={classList:{toggle(){}},addEventListener(){}};
  const sandbox={
    Worker,fetch,Response,URL,Blob,clearTimeout,location:{href:'https://fixture/'},
    navigator:{hardwareConcurrency:1},setTimeout(fn,ms){
      const timer=setTimeout(fn,ms);
      if(ms>=5000)timer.unref();
      return timer;
    },
    document:{querySelector:()=>({src:'library'}),getElementById:id=>id==='editor-status'?status:{addEventListener(){}},addEventListener(){}}
  };
  vm.runInNewContext(script('class History'),sandbox);
  vm.runInNewContext(script('root.createCivitasBlocks='),sandbox);
  const meta={count:2,mode:'by-district',names:{},locked:{}};
  const state={name:'Town',status,meta};
  const editor=sandbox.createCivitasBlocks({
    readOnly:()=>false,dataDir:()=>'data/CA/',pointedCity:()=>state.name,meta:()=>meta,
    setMeta:m=>Object.assign(meta,m),shapes:s=>state.shapes=s,staticKeys:()=>['pop20'],
    dynamicKeys:()=>[],allKeys:()=>['pop20'],voteWeighted:()=>false,
    refresh(){},zoom(){},markDirty(){},persist(){},changed(){},geometryChanged(){}
  });
  const parents=['A|1','B|2'].map((_id,i)=>({
    _id,city:'Other',districtId:null,pop20:i?5:10,precinct:String(i+1),county:_id[0]
  }));
  editor.initialize(parents);
  async function paint(district){
    editor.apply(parents[1],district===null?'eraser':'paint','city',district,meta.locked,false);
    editor.finish(); // pointerup, before the asynchronous city operation settles
    for(let i=0;editor.busy&&i<500;i++)await new Promise(r=>setTimeout(r,2));
    assert.equal(editor.busy,false);
  }
  const pop=d=>state.shapes.filter(s=>s.districtId===d).reduce((sum,s)=>sum+s.pop20,0);
  return {editor,state,parents,paint,pop};
}

test('generated City tool crosses county lines, preserves locks and supports undo, redo and erasing',async()=>{
  assert.match(page,/id="paintby-city"/);
  assert.match(page,/city: document.getElementById\('paintby-city'\)/);
  const {editor,state,paint,pop,parents}=fixture();
  await paint(1);
  assert.equal(pop(1),12,state.status.textContent);
  assert.equal(pop(null),3);
  const save=editor.exportState();
  assert.equal(save.history.commands.length,1);
  assert.deepEqual(Object.keys(save.blockOverrides['B|2']),['77:town']);
  await editor.undoRedo('undo');
  assert.equal(pop(null),15);
  await editor.undoRedo('redo');
  assert.equal(pop(1),12);
  state.meta.locked[1]=true;
  await paint(2);
  assert.equal(pop(1),12);
  assert.match(state.status.textContent,/locked/);
  state.meta.locked[1]=false;
  await paint(2);
  assert.equal(pop(2),12);
  await paint(null);
  assert.equal(pop(null),15);
  parents[0].districtId=1;
  await editor.restore(save);
  assert.equal(pop(1),12);
  const shares=await editor.cityShares('Town');
  assert.equal(shares.reduce((n,s)=>n+(s.share?s.share(s.unit.pop20,false):s.unit.pop20),0),12);
});

test('pre-cut saves cover every fragment of an old block and keep its rounded total',async()=>{
  const {editor,parents,paint,pop}=fixture();
  await editor.restore({blockOverrides:{'B|2':{'77':2}}});
  assert.equal(pop(2),3);
  await editor.openBlocks(parents[1]);
  assert.equal(pop(2),3);
  editor.closeBlocks();
  await paint(1);
  assert.equal(pop(2),1);
  assert.equal(pop(1),12);
  assert.equal(pop(null),2);
});

test('an outside click, old manifest or missing cut file cannot partially paint a city',async()=>{
  for(const options of [{},{legacy:true},{failure:true}]){
    const {editor,paint,pop,state}=fixture(options);
    if(!options.legacy&&!options.failure)state.name=null;
    await paint(1);
    assert.equal(pop(null),15);
    assert.equal(editor.exportState().history,undefined);
    assert.match(state.status.textContent,/incorporated city|Missing city cuts|Could not load block data/);
  }
});
