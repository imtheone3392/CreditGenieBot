const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname,'index.html'),'utf8');
const script = html.match(/<script>([\s\S]+?)<\/script>/)[1];
// JS syntax and the key interactive controls must be present.
new vm.Script(script);
for (const id of ['homePostForm','homePhotoTools','storyCreate','storyComposer','storyViewer','clubEditDialog','profileSearchForm','postActivityList','readPostActivity']) {
  assert.ok(html.includes('id="'+id+'"'),id+' is missing');
}
assert.equal(html.includes('React on profile'),false);
for(const mode of ['community','friends','saved']) assert.ok(html.includes('data-feed-mode="'+mode+'"'));
// Render a feed item in isolation with the same rendering code used in the app.
const context=vm.createContext({
  currentUser:{member_id:1},
  esc:v=>String(v??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;'),
  prettyTime:v=>v, homeAvatar:()=>'<span>Avatar</span>',
  postCommentsMarkup:id=>'<details data-comment-post="'+id+'"></details>'
});
vm.runInContext(script.slice(script.indexOf('const clubReactions='),script.indexOf('function clearClubPhoto('))+
  script.slice(script.indexOf('function reactionSummary('),script.indexOf('function updateClubReaction(')),context);
const post={id:5,user_id:1,display_name:'Member',body:'<test>',created_at:'2026-12-19',published:true,likes:2,reactions:{love:2},reaction:'love',saved:true,comment_count:1,image:''};
const rendered=vm.runInContext('clubPostMarkup('+JSON.stringify(post)+')',context);
for(const label of ['&lt;test&gt;','❤️ Love','2 reactions','1 comments','Edit text','Delete post','Remove bookmark','data-club-reaction="support"'])assert.ok(rendered.includes(label),label);
assert.equal(rendered.includes('<test>'),false);
console.log('Social feed UI syntax and rendering checks passed.');
