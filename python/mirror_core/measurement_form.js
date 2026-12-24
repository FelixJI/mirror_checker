'use strict';

// 本批页面的编号、顺序与接缝来自打印引用。所有录入值先按原文保留，核对时才换算。
function measurementSheet(referenceText, schemaVersion) {
  const ref=JSON.parse(referenceText), sections=[[],[],[]], fields=new Map();
  const single=ref.strips.length===1;
  const sides=Object.fromEntries(ref.strips.map(s=>[
    s.strip_id,single?'单条':s.x_center_layout_mm<0?'左条':'右条',
  ]));
  // 自定义条名可能以数字结尾，不能让 main 的 #2 横边与 main2 的均值共用一栏。
  const stripKey=id=>id==='left'||id==='right'?id:'strip-'+id+'-';
  const steps=['记录本次安装','核对打印与拼缝','登记位置关系','复核与导出'];
  const group=(step,title,note,fold=false)=>{
    const item={step,title,note,fold,fields:[]};
    sections[step].push(item);
    return item;
  };
  function field(g,key,title,settings={}) {
    const spec={key,title,step:g.step,group:g.title,...settings};
    g.fields.push(spec);
    fields.set(key,spec);
  }
  function reading(g,key,title,options={}) {
    field(g,key,title,{unit:'mm',numeric:true,...options});
  }
  function tools(g,key,unit='mm') {
    const set={...g,fields:[]};
    g.tools=set.fields;
    field(set,key+'Tool','量具或方法');
    reading(set,key+'Res','分辨率',{unit});
    reading(set,key+'Err','估计误差 ±',{unit});
  }
  const basic=group(0,'安装记录','布局名可以沿用。重新粘贴或移动条带后请换一个安装编号。两项以英文字母或数字开头，允许下划线、短横线，各最多 41 位，禁止连续的两个短横线。');
  field(basic,'provenance','记录来源',{required:true,choices:{synthetic:'合成演练',device:'实物记录'}});
  field(basic,'operator','记录人',{required:true});
  field(basic,'layout','布局名',{required:true});
  field(basic,'installation','安装编号',{required:true});
  field(basic,'utc','安装时间 · UTC',{required:true,placeholder:'年-月-日 时:分（24 小时制）'});
  const paper=group(1,'100 mm 检查线','按 100% 打印，关闭适应页面。填写尺上读到的毫米数，程序会除以 100。超出 90–110 mm 请先查打印设置。');
  reading(paper,'scaleX','横线 CHECK X');
  reading(paper,'scaleY','纵线 CHECK Y');
  tools(paper,'scale');
  for (const strip of ref.strips) {
    const sid=stripKey(strip.strip_id), side=sides[strip.strip_id];
    const tag=group(1,side+' · 标记边长','量黑色外边，不含留白。标称 '+ref.strip.tag_side_mm+' mm。若用整条均值，请分别量至少 3 枚再填写。逐枚录入可以留空均值。');
    reading(tag,sid+'X',side+'横向均值',{edge:true});
    reading(tag,sid+'Y',side+'纵向均值',{edge:true});
    tools(tag,sid+'Side');
    const tags=group(1,side+' · 逐枚边长（可选）','使用本条边长的量具。仅覆盖已填的轴，未填轴沿用上面的均值，没有均值则为未知。',true);
    for (const m of strip.markers) {
      for (const axis of ['X','Y']) reading(tags,sid+m.tag_id+axis,'第 '+(m.page_index+1)+' 页 · #'+m.tag_id+' '+(axis==='X'?'横':'纵'),{edge:true});
    }
    if (strip.seams.length) {
      const join=group(1,side+' · 接缝','量上方标记下缘到下方标记上缘的距离，按实际页号填写。不要量中心距或纸张间隙。');
      for (const seam of strip.seams) {
        const pages=seam.between_pages.map(n=>n+1).join('–');
        reading(join,sid+'Gap'+seam.seam_index,'第 '+pages+' 页 · #'+seam.tag_above+' 至 #'+seam.tag_below,{gap:true});
      }
      tools(join,sid+'Seam');
    }
  }
  if (!single) {
    const spacing=group(2,'双条相对位置','从印刷面看，x 向右，y 向上。高差填右条顶端减左条顶端，右条更低时填负数。');
    reading(spacing,'separation','两条中线间距');
    reading(spacing,'offset','顶端高差 · 右减左',{signed:true});
    tools(spacing,'spacing');
    const tilt=group(2,'双条朝向','仅填实测关系。倾角表示左条转到右条，绕 L 轴按右手法则取正。如果两条平行但错层，需用高级 JSON 登记两条完整位姿。');
    field(tilt,'plane','共面核对',{choices:{checked_coplanar:'确认共面',not_coplanar:'确认不共面'}});
    field(tilt,'axis','相对转轴',{choices:{x:'L 的 x 轴',y:'L 的 y 轴',z:'L 的 z 轴'}});
    reading(tilt,'angle','相对转角',{signed:true,unit:'°'});
    tools(tilt,'tilt','°');
  }
  const glass=group(2,'玻璃厚度（可选）','只填实测厚度。请另外记录玻璃前表面的位置。',true);
  reading(glass,'thickness','玻璃厚度');
  tools(glass,'glass');
  const origin=single?'L 原点在条带顶端中线。':'L 原点在两条顶端中点。';
  const pose=group(2,'镜面参考 · L → M',origin+'M 是玻璃前表面参考系。填写 L 原点在 M 中的三个坐标，单位 mm。每个零都需有依据。还未确定关系时请先保存草稿。');
  field(pose,'method','如何确定原点和轴向',{required:true,wide:true});
  field(pose,'rotation','两系轴向',{required:true,wide:true,choices:{aligned:'已确认三轴分别同向',matrix:'输入已知旋转矩阵'}});
  for (const axis of 'XYZ') reading(pose,'t'+axis,'L 原点在 M 中的 '+axis.toLowerCase(),{required:true,signed:true});
  tools(pose,'pose');
  const matrix=group(2,'旋转矩阵 · 按行填写','将 L 中的向量变换到 M。填三行右手正交矩阵，不含缩放，不能用零矩阵代替未知。');
  matrix.matrix=true;
  for (let i=1;i<=3;i++) for (let j=1;j<=3;j++) {
    reading(matrix,'r'+i+j,'第 '+i+' 行 '+j+' 列',{signed:true,unit:'',required:true});
  }

  const draftKind='mirror_checker.layout_draft';
  function saveDraft(values,step) {
    return JSON.stringify({kind:draftKind,version:1,reference:referenceText,step,values},null,2);
  }
  function readDraft(text) {
    if (text.length>4000000) throw Error('草稿过大。请选择这张表保存的草稿。');
    if (text.includes('\uFFFD')) throw Error('草稿中有无法识别的字符，请核对 UTF-8 原件。');
    let data;
    try {data=JSON.parse(text.replace(/^\uFEFF/,''))} catch {throw Error('无法读取草稿，请核对下载是否完整。')}
    if (data?.kind!==draftKind || data.version!==1) {
      throw Error('请选择测量草稿。已导出的测量表或高级 JSON 请直接用 register 登记。');
    }
    if (data.reference!==referenceText) throw Error('草稿与本批打印件的模板、码字或分页不一致。请用原批次的表单打开。');
    const v=data.values;
    if (!v || typeof v!=='object' || Array.isArray(v) || Object.keys(v).length!==fields.size ||
        !Number.isInteger(data.step) || !steps[data.step]) throw Error('草稿缺少记录，请找回完整副本。');
    for (const [key,spec] of fields) {
      if (typeof v[key]!=='string' || v[key].length>500 || /[\r\n\u0000]/.test(v[key]) ||
          (spec.choices && v[key] && !Object.hasOwn(spec.choices,v[key]))) {
        throw Error('无法读取「'+spec.title+'」。请找回完整草稿。');
      }
    }
    return data;
  }

  // 条带的局部 s 轴朝下。在同一平面上分别沿两条的横纵轴检查黑边投影。
  function crossing(left,right,dx,dy,axis,angle) {
    if (axis!=='z' && Math.abs(Math.sin(angle))>=1e-8) return;
    const radians=axis==='z'?angle:0;
    const c=Math.cos(radians), s=Math.sin(radians);
    const flipped=axis==='x' && Math.cos(angle)<0;
    const sum=(a,b,d)=>a+b-Math.abs(d)>2e-6;
    const projected=(u,v)=>Math.abs(c)*u+Math.abs(s)*v;
    for (const b of right) {
      const x=dx+b.center*s;
      const y=dy+(flipped?1:-1)*b.center*c;
      for (const a of left) {
        const distance=y+a.center;
        if (sum(a.x,projected(b.x,b.y),x) && sum(a.y,projected(b.y,b.x),distance)
            && sum(b.x,projected(a.x,a.y),c*x+s*distance)
            && sum(b.y,projected(a.y,a.x),c*distance-s*x)) return [a.id,b.id];
      }
    }
  }

  function collect(values) {
    const issues=[], readings=[], unknown=[], numbers={}, usedTools=new Set();
    const get=key=>(values[key] || '').trim();
    const fail=(key,message)=>{
      if (!issues.some(i=>i.key===key)) issues.push({key,message});
    };
    for (const [key,spec] of fields) {
      if (spec.group===matrix.title && get('rotation')!=='matrix') continue;
      const raw=get(key);
      if (!raw) {
        if (spec.required) fail(key,'请填写');
        continue;
      }
      if (spec.choices && !Object.hasOwn(spec.choices,raw)) fail(key,'请重新选择');
      if (!spec.numeric) continue;
      const n=Number(raw);
      if (!/^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(raw) || !Number.isFinite(n)
          || (n/1000===0 && /[1-9]/.test(raw.split(/e/i)[0]))) {
        fail(key,'请填写可换算的有限数字，小数点用 .');
      } else if (key==='scaleX'||key==='scaleY') {
        if (n<90||n>110) fail(key,'请填写 90–110 mm 的实测长度，超出时先检查打印比例');
      } else if (spec.unit==='mm' && Math.abs(n)*1000>Number.MAX_SAFE_INTEGER) {
        fail(key,'读数过大，无法保留布局精度。请核对单位');
      } else if (!spec.signed) {
        if (spec.gap ? n<0 : n<=0) fail(key,spec.gap?'不能为负数':'必须大于零');
        if ((spec.edge || key==='separation') && n<.001) fail(key,'低于布局角点的 0.001 mm 记录精度。请核对单位');
      }
      numbers[key]=n;
    }
    for (const k of ['layout','installation']) {
      if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$/.test(get(k)) || get(k).includes('--')) {
        fail(k,'请核对命名，不能有空格或连续的两个短横线');
      }
    }
    const utc=get('utc').replace(' ','T')+':00Z';
    if (!/^[1-9]\d{3}-\d\d-\d\dT\d\d:\d\d:00Z$/.test(utc) || !Number.isFinite(Date.parse(utc))
        || new Date(utc).toISOString()!==utc.replace('Z','.000Z')) fail('utc','按 YYYY-MM-DD HH:mm 填写有效的 UTC 时间');

    function tool(prefix,angular=false) {
      usedTools.add(prefix);
      for (const suffix of ['Tool','Res','Err']) {
        if (!get(prefix+suffix)) fail(prefix+suffix,'测量值需要说明量具、分辨率与估计误差');
      }
      const name=get(prefix+'Tool'), res=numbers[prefix+'Res'], err=numbers[prefix+'Err'];
      return angular
        ? {tool:name,resolution_rad:radians(res),error_estimate_rad:radians(err)}
        : {tool:name,resolution_m:res/1000,error_estimate_m:err/1000};
    }
    function measure(key,prefix,divisor=1000) {
      if (!get(key)) return 'unknown';
      return {measured:{value:numbers[key]/divisor,...tool(prefix)}};
    }
    const radians=n=>n/180*Math.PI;
    const scale={x:measure('scaleX','scale',100),y:measure('scaleY','scale',100)};
    for (const k of ['scaleX','scaleY']) if (!get(k)) unknown.push(fields.get(k).title+' 未量，按 100% 计算');
    const rectangles=[];
    const strips=ref.strips.map(strip=>{
      const sid=stripKey(strip.strip_id), side=sides[strip.strip_id];
      const tag_side={}, tags={};
      for (const [axis,key] of [['X','horizontal_m'],['Y','vertical_m']]) {
        tag_side[key]=measure(sid+axis,sid+'Side');
        let missing=0;
        for (const m of strip.markers) {
          const k=sid+m.tag_id+axis;
          if (get(k)) {
            tags[m.tag_id]??={};
            tags[m.tag_id][key]=measure(k,sid+'Side');
          } else if (tag_side[key]==='unknown') missing++;
        }
        if (missing) unknown.push(side+' '+missing+' 枚'+(axis==='X'?'横':'纵')+'向未量，按标称边长和打印比例计算');
      }
      const joint=new Map();
      const seams=strip.seams.map(({seam_index,tag_below})=>{
        const key=sid+'Gap'+seam_index;
        const gap=measure(key,sid+'Seam');
        if (gap==='unknown') unknown.push(side+' '+fields.get(key).title+' 未量，按缩放后的位置计算');
        else joint.set(tag_below,gap.measured.value);
        return {seam_index,edge_gap_m:gap};
      });
      // 有实测接缝时，两标记之间的距离由黑边间隙决定。其他相邻对用缩放后的中心距。
      const sx=scale.x.measured?.value ?? 1, sy=scale.y.measured?.value ?? 1;
      const half=(id,axis,factor)=>(tags[id]?.[axis]?.measured?.value
        ?? tag_side[axis].measured?.value ?? ref.strip.tag_side_mm*factor/1000)/2;
      const ordered=[...strip.markers].sort((a,b)=>a.center_s_mm-b.center_s_mm);
      const boxes=[];
      for (const m of ordered) {
        const id=m.tag_id, prev=boxes.at(-1);
        const x=half(id,'horizontal_m',sx), y=half(id,'vertical_m',sy);
        const nominal=m.center_s_mm*sy/1000;
        let center=nominal;
        if (prev) {
          const pitch=joint.has(id)?prev.y+y+joint.get(id):nominal-prev.nominal;
          center=prev.center+pitch;
          if (prev.y+y-pitch>2e-6) {
            for (const tag of [prev.id,id]) {
              const individual=sid+tag+'Y';
              const key=get(individual)?individual:get(sid+'Y')?sid+'Y':'scaleY';
              fail(key,side+' #'+prev.id+' 与 #'+id+' 黑边重叠。请核对纵向边长、检查线、接缝和毫米单位');
            }
          }
        }
        boxes.push({id,center,nominal,x,y});
      }
      rectangles[strip.x_center_layout_mm>0?1:0]=boxes;
      return {strip_id:strip.strip_id,tag_side,tags,seams};
    });

    let relations={};
    if (!single) {
      const plane=get('plane') || 'unknown';
      relations={
        center_separation_m:measure('separation','spacing'),
        longitudinal_origin_offset_m:measure('offset','spacing'),
        coplanarity:plane,relative_tilt:'unknown',
      };
      if (!get('separation')) unknown.push('间距未量，按标称 '+ref.nominal_center_separation_mm+' mm 计算');
      if (!get('offset')) unknown.push('高差未量，按等高计算');
      if (!get('plane')) unknown.push('共面性未核对');
      if (plane!=='checked_coplanar') unknown.push('顶端沿 z 的距离未量，几何按零计算');
      if (get('angle') || get('axis')) {
        if (!get('angle')) fail('angle','请填实测转角，未知时清空转轴');
        if (!get('axis')) fail('axis','请选实测转轴');
        const axis={x:[1,0,0],y:[0,1,0],z:[0,0,1]}[get('axis')];
        const angle_rad=radians(numbers.angle);
        relations.relative_tilt={axis,angle_rad,...tool('tilt',true)};
        if (Math.abs(numbers.angle)>180) fail('angle','请按 -180° 至 180° 表示');
        const parallel=get('axis')==='z' || Math.abs(Math.sin(angle_rad))<1e-8;
        if (plane==='checked_coplanar' && !parallel) fail('plane','转角与共面记录不符，请核对转轴和角度');
        if (plane==='not_coplanar' && parallel) fail('plane','平行但错层时请用高级 JSON 登记双条位姿');
      } else {
        unknown.push('相对转角未知，按同向计算');
        if (plane==='not_coplanar') fail('axis','不共面需实测倾角，平行错层请用高级 JSON 登记');
      }
    }
    if (!single && !issues.length) {
      const dx=relations.center_separation_m.measured?.value ?? ref.nominal_center_separation_mm/1000;
      const dy=relations.longitudinal_origin_offset_m.measured?.value ?? 0;
      const pair=crossing(...rectangles,dx,dy,get('axis'),relations.relative_tilt.angle_rad ?? 0);
      if (pair) fail('separation','按所填位置与未知项假设，左条 #'+pair[0]+' 与右条 #'+pair[1]+
        ' 黑边重叠。请核对中线间距、高差、边长和倾角。平行错层请用高级 JSON 登记');
    }

    if (get('rotation')==='aligned' && matrix.fields.some(f=>get(f.key))) {
      fail('rotation','还有矩阵读数。请选用矩阵，或核实并清空原读数后确认同向');
    }
    let rotation=[[1,0,0],[0,1,0],[0,0,1]];
    if (get('rotation')==='matrix') {
      rotation=[1,2,3].map(i=>[1,2,3].map(j=>numbers['r'+i+j]));
      const [a,b,c]=rotation;
      const cross=[a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]];
      // 与电脑端一致，计入九个矩阵分量各自保留六位小数带来的舍入。
      if (rotation.flat().every(Number.isFinite)) {
        const dot=(x,y)=>x.reduce((sum,v,i)=>sum+v*y[i],0);
        const errors=rotation.flatMap((row,i)=>rotation.map((other,j)=>dot(row,other)-Number(i===j)));
        const rounding=1.5e-6;
        if (!(dot(cross,c)>0 && Math.hypot(...errors)<=2*rounding+rounding**2)) {
          fail('r11','矩阵应为右手正交旋转。请核对行列、方向并保留至少六位小数');
        }
      }
    }
    const translation_m=['tX','tY','tZ'].map(key=>numbers[key]/1000);
    const mirror={
      T_M_L:{from_frame:'L',to_frame:'M',convention:'T_A_B',rotation,translation_m},
      method:get('method'),glass_thickness:measure('thickness','glass'),
      uncertainty:{translation_m:tool('pose'),rotation:'unknown'},
    };
    for (const section of sections.flat()) {
      if (!section.tools || !section.tools.some(f=>get(f.key))) continue;
      const key=section.tools[0].key;
      if (!usedTools.has(key.slice(0,-4))) fail(key,'还未填写这组量具的读数。请补充读数或清空量具栏');
    }
    if (!get('thickness')) unknown.push('玻璃厚度未知');
    unknown.push('镜面参考旋转的不确定度未知。如有测量依据，按指南用高级 JSON 补录');
    for (const [key,spec] of fields) {
      if (spec.group===matrix.title && get('rotation')!=='matrix') continue;
      if (get(key)) readings.push({key,label:spec.group+' · '+spec.title,
        value:spec.choices?.[get(key)] || (get(key)+(spec.unit?' '+spec.unit:''))});
    }
    if (issues.length) return {issues,readings,unknown,json:null};

    const installation={installation_id:get('installation'),operator:get('operator'),installed_utc:utc,photos:[]};
    const doc={schema_version:schemaVersion,provenance:get('provenance'),layout_name:get('layout'),
      print_scale:scale,strips,strip_relations:relations,mirror_reference:mirror,installation};
    // 码表可包含超过浏览器安全整数范围的码字，直接拼入生成时的引用原文。
    const json='{\n  "template": '+referenceText+','+JSON.stringify(doc,null,2).slice(1)+'\n';
    return {issues,readings,unknown,json};
  }
  return {ref,fields,sections,steps,sides,readDraft,saveDraft,collect};
}
