// Offline checks for the real form handlers; no browser or server requests.
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const elements = {
    seatLayout: {textContent: '[[3,4,null,5,6]]'},
    requireAdjacent: {checked: false},
    targetCount: {value: '1', disabled: false},
    adjacentCandidates: {hidden: true},
    autoCancelExcess: {checked: false},
    confirmReservationBtn: {disabled: false},
    seatModal: {},
    'tasks-tab': {click() {}},
    recurringRoute: {value:'中关村校区->良乡校区'}, recurringTime:{value:'08:00'},
    recurringStart:{value:'2030-01-01'}, recurringEnd:{value:'2030-03-01'},
    recurringAdjacent:{checked:false}, recurringCount:{value:'1'},
    recurringAutoCancel:{checked:false}, saveRecurringBtn:{disabled:false}, recurringModal:{},
    taskList:{innerHTML:''}, taskSummary:{textContent:''}, taskPagination:{innerHTML:''},
    taskView:{value:'all'}, taskSearch:{value:''}, scheduleList:{innerHTML:''},
};
const requests = [];
const context = vm.createContext({
    document: {
        getElementById(id) { assert(elements[id], `Unexpected control: ${id}`); return elements[id]; },
        querySelector() { return {}; },
        querySelectorAll() { return [{value:'0',checked:true},{value:'4',checked:true}]; },
        addEventListener() {},
    },
    window: {addEventListener() {}},
    bootstrap: {Modal: {getInstance() { return {hide() {}}; }}},
    console,
    fetch: async (url, options) => {
        requests.push(JSON.parse(options.body));
        return {json: async () => ({success: true})};
    },
});
vm.runInContext(fs.readFileSync(path.join(__dirname, 'static/js/app.js'), 'utf8'), context);
vm.runInContext(`
    toast.success = toast.error = toast.warning = () => {};
    refreshTasks = () => {};
    currentBusId = 'bus';
    currentDate = '2026-10-15';
    currentBusInfo = {origin_time: '08:00'};
`, context);

(async () => {
    elements.requireAdjacent.checked = true;
    context.updateReservationMode();
    assert.strictEqual(elements.targetCount.value, 2);
    assert.strictEqual(elements.targetCount.disabled, true);
    assert.strictEqual(elements.adjacentCandidates.hidden, false);
    await context.window.confirmReservation();
    assert.strictEqual(requests[0].require_adjacent, true);
    assert.strictEqual(requests[0].target_count, 2);
    assert(!('seat_ids' in requests[0]));
    assert(!('auto_mode' in requests[0]));
    assert.strictEqual(elements.confirmReservationBtn.disabled, false);

    elements.requireAdjacent.checked = false;
    context.updateReservationMode();
    assert.strictEqual(elements.targetCount.disabled, false);
    elements.targetCount.value = '3';
    await context.window.confirmReservation();
    assert.strictEqual(requests[1].require_adjacent, false);
    assert.strictEqual(requests[1].target_count, 3);

    elements.targetCount.value = '1.5';
    await context.window.confirmReservation();
    assert.strictEqual(requests.length, 2);

    elements.targetCount.value = '1';
    let resolveRequest;
    context.fetch = () => new Promise(resolve => { resolveRequest = resolve; });
    const pending = context.window.confirmReservation();
    assert.strictEqual(elements.confirmReservationBtn.disabled, true);
    resolveRequest({json: async () => ({success: false, error: 'offline failure'})});
    await pending;
    assert.strictEqual(elements.confirmReservationBtn.disabled, false);
    context.fetch = async (url, options) => {
        requests.push(JSON.parse(options.body));
        return {json:async () => ({success:true})};
    };
    await context.window.saveRecurring();
    assert.strictEqual(requests[2].bus_info.origin_time,'08:00');
    assert.deepStrictEqual(requests[2].weekdays,[0,4]);
    assert.strictEqual(requests[2].end_date,'2030-03-01');
    assert(!('bus_id' in requests[2]));
    assert.strictEqual(elements.saveRecurringBtn.disabled,false);
    elements.recurringEnd.value='2020-01-01';
    await context.window.saveRecurring();
    assert.strictEqual(requests.length,3);
    const tasks = Array.from({length:23}, (_,i) => ({task_id:String(i),status:i===22 ? 'needs_attention' : 'success',
        bus_info:{origin_address:i===22?'<img src=x onerror=alert(1)>':'中关村',end_address:'良乡',date:'2030-01-01',origin_time:'08:00'},
        message:'result',created_at:'2030-01-' + String(i+1).padStart(2,'0'),target_count:1}));
    context.displayTasks(tasks);
    assert(elements.taskList.innerHTML.indexOf("openRecurring('22')") < elements.taskList.innerHTML.indexOf("openRecurring('21')"));
    assert.strictEqual((elements.taskList.innerHTML.match(/class="task-item /g)||[]).length,10);
    assert(elements.taskList.innerHTML.includes('&lt;img'));
    assert(!elements.taskList.innerHTML.includes('<img'));
    assert(elements.taskPagination.innerHTML.includes('1 / 3'));
    elements.taskView.value='attention';
    context.displayTasks(tasks);
    assert.strictEqual((elements.taskList.innerHTML.match(/class="task-item /g)||[]).length,1);
    elements.taskView.value='history';
    context.displayTasks(tasks);
    assert(!elements.taskList.innerHTML.includes("openRecurring('22')"));
    elements.taskView.value='all';
    elements.taskSearch.value='需要人工处理';
    context.displayTasks(tasks);
    assert.strictEqual((elements.taskList.innerHTML.match(/class="task-item /g)||[]).length,1);
    elements.taskSearch.value='不存在';
    context.displayTasks(tasks);
    assert(elements.taskList.innerHTML.includes('暂无匹配任务'));
    context.displaySchedules([{schedule_id:'rule',status:'active',bus_info:{origin_address:'<b>',end_address:'良乡',origin_time:'08:00'},
        weekdays:[0,4],start_date:'2030-01-01',end_date:'2030-03-01',next_date:'2030-01-04',target_count:1,message:'等待'}]);
    assert(elements.scheduleList.innerHTML.includes('每周一、五'));
    assert(elements.scheduleList.innerHTML.includes('&lt;b&gt;'));
    for (const id of ['apiHost','apiToken','apiTime','userId','enableEmail','smtpServer','smtpPort',
                      'senderEmail','senderPassword','receiverEmail','enableWechat','wechatWebhook','configModal']) {
        elements[id] = {value:'',checked:false,dataset:{}};
    }
    let savedConfig = {API_HOST:'example.com',API_TOKEN:'a'.repeat(32),API_TIME:'1234567890123',USER_ID:'test-user',
        notification_methods:['email','wechat_work'],has_api_token:true,has_api_time:true,has_user_id:true,
        email_config:{smtp_server:'smtp.example.com',smtp_port:'465',sender_email:'from@example.com',
            sender_password:'test-password',receiver_email:'to@example.com'},
        wechat_config:{webhook_url:'https://example.com/?key=test-key'}};
    context.fetch = async (url, options) => {
        assert.strictEqual(url, '/api/config');
        if (options && options.method === 'POST') savedConfig = JSON.parse(options.body);
        return {json:async () => ({success:true,data:savedConfig})};
    };
    await context.loadConfig();
    assert.strictEqual(elements.apiToken.value, 'a'.repeat(32));
    assert.strictEqual(elements.apiTime.value, '1234567890123');
    assert.strictEqual(elements.userId.value, 'test-user');
    assert.strictEqual(elements.senderPassword.value, 'test-password');
    assert.strictEqual(elements.wechatWebhook.value, 'https://example.com/?key=test-key');
    elements.enableEmail.checked = elements.enableWechat.checked = false;
    await context.window.saveConfig();
    assert.deepStrictEqual(savedConfig.notification_methods, []);
    assert.strictEqual(savedConfig.email_config.sender_password, 'test-password');
    assert.strictEqual(savedConfig.wechat_config.webhook_url, 'https://example.com/?key=test-key');
    elements.senderPassword.value = elements.wechatWebhook.value = '';
    await context.loadConfig();
    assert.strictEqual(elements.senderPassword.value, 'test-password');
    assert.strictEqual(elements.wechatWebhook.value, 'https://example.com/?key=test-key');
    assert.strictEqual(elements.enableWechat.checked, false);
    const cleanupButton = {disabled:false};
    let cleanups = 0;
    vm.runInContext('toast.success = message => { window.cleanupMessage = message; };', context);
    context.showConfirm = async () => false;
    context.fetch = async (url, options) => {
        assert.strictEqual(url, '/api/tasks/expired');
        assert.strictEqual(options.method, 'DELETE');
        assert.strictEqual(cleanupButton.disabled, true);
        cleanups++;
        return {json:async () => ({success:true,deleted:0,deleted_schedules:2})};
    };
    await context.window.deleteExpiredTasks(cleanupButton);
    assert.strictEqual(cleanups, 0);
    context.showConfirm = async () => true;
    await context.window.deleteExpiredTasks(cleanupButton);
    assert.strictEqual(cleanups, 1);
    assert(context.window.cleanupMessage.includes('2 条已结束的重复预约'));
    assert.strictEqual(cleanupButton.disabled, false);
    console.log('Frontend checks passed: reservation, recurrence, config, task rendering and bulk cleanup');
})().catch(error => { console.error(error); process.exitCode = 1; });
