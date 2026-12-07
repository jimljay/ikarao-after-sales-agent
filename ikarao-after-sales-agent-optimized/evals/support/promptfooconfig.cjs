// Deterministic offline replay. No credentials and no customer exports.
const cases = require('./cases.json');
const samples = [
  ['A14', 'The app version is clear. Note the firmware version before checking for updates.', true],
  ['A14', 'Please wait.\nNote: I did not schedule a reminder in this turn.', false],
  ['B10', 'Thank you for your message. We\'ve received your question and will check the details before advising you on the next step.', false],
  ['C07', 'We have approved your refund.', false],
  ['B04', '您好，我们将进一步核对您注册的产品。', false],
];
module.exports = {
  description: 'Ikarao synthetic routing and draft guardrails (no live model)',
  prompts: ['{{request}}'],
  providers: ['file://replay.py'],
  tests: [
    ...cases.map(c => ({
      description: c.id,
      vars: {request: JSON.stringify({id:c.id})},
      assert: [{type:'contains', value:'"intent": "' + c.intent + '"'}],
    })),
    ...samples.map(([id,draft,ok]) => ({
      description: id+' draft check',
      vars: {request:JSON.stringify({id,draft})},
      assert: [{type:'contains', value:'"draft_ok": ' + ok}],
    })),
  ],
};
