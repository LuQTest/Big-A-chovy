import {radarTags as tags} from '../src/radarTags.ts'
import assert from 'node:assert/strict'
const t=Date.parse('2026-01-06T13:31:00+08:00')/1000;
const s={code:'000001',name:'模拟',priceAt:t,sourceAt:t,radarTracked:true,radarAmount:[null,null],radarFlow:[null,null,null]};
let cases=0;
function test(path,expected,changes={},now=t,funds=true){
 const price=path.at(-1);
 const o={...s,price,changePct:(price/10-1)*100,history:path.map((p,i)=>({price:p,at:t-(path.length-1-i)*15})),...changes}
 assert.deepEqual(tags(o,now,funds),expected);cases++;
}
test([9,9],[]);
test([9,9.4],['open']);
test([9,9.4,9],['back']);
test([9.4,9],[]);
test([9,9.4,9,9.1],['open']);
test([9,9,9],['burst'],{radarAmount:[1e7,null]});
test([9,9],['burst'],{radarAmount:[3e6,4e6]});
test([9,9],[],{radarAmount:[3e6,null]});
test([9,9],[],{radarAmount:[3e6,4.1e6]});
test([9,9],['turn'],{radarFlow:[10,20,2]});
test([9,9],[],{radarFlow:[10,20,12]});
test([9,9],[],{radarFlow:[10,20,null]});
test([9,9],[],{radarFlow:[10,20,-1],sourceAt:t-31});
test([9,9],[],{radarFlow:[10,20,-1]},t,false);
test([9,9.1],['open','burst','turn'],{radarFlow:[10,20,0],radarAmount:[2e7]});
test([9,9.1],[],{},t+31);
test([9,9.1],[],{name:'*ST模拟'});
test([9,9.1],[],{history:[{at:t-45,price:9},{at:t,price:9.1}]});
test([8,8.2],['open'],{code:'300001'});
test([9,9.1],[],{code:'300001'});
test([9,9.1,9.2,9.3,9.3,9.4,9.4],[]);
test([9,9.1,9,9,9,9,9,9],[]);
test([9.01,9.25],['open'],{changePct:(9.25/10.01-1)*100});
test([8.11,8.50,8.11],['back'],{changePct:(8.11/9.01-1)*100});
console.log(cases,'passed');
