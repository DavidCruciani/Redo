const statuses = [
    { id: 'created', label: 'Created' },
    { id: 'ongoing', label: 'Ongoing' },
    { id: 'review', label: 'Under review' },
    { id: 'closed', label: 'Closed' },
];
const openStatuses = statuses.filter(status => status.id !== 'closed');
const colors = [
    { id: 'pine', label: 'Pine' },
    { id: 'iris', label: 'Iris' },
    { id: 'sand', label: 'Sand' },
    { id: 'lake', label: 'Lake' },
];
let csrf = document.querySelector('meta[name="csrf-token"]').content;
let csrfRefresh = null;
const workspaceTitle = document.title;
const shortDate = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric' });
const datedYear = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
const changeLabels = { added: 'Added', modified: 'Modified', deleted: 'Deleted' };
const responsesPath = '/responses';

function diffRows(patch) {
    let before = 0;
    let after = 0;
    return patch ? patch.split('\n').map(text => {
        const hunk = text.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
        if (hunk) {
            before = Number(hunk[1]);
            after = Number(hunk[2]);
            return { kind: 'hunk', text };
        }
        if (text.startsWith('+')) return { kind: 'add', after: after++, text };
        if (text.startsWith('-')) return { kind: 'remove', before: before++, text };
        if (text.startsWith(' ')) return { kind: 'context', before: before++, after: after++, text };
        return { kind: 'note', text };
    }) : [];
}

async function request(path = '', method = 'GET', body) {
    const headers = { Accept: 'application/json' };
    if (method !== 'GET') {
        headers['Content-Type'] = 'application/json';
        headers['X-CSRFToken'] = csrf;
    }
    const options = {
        method, headers, body: body === undefined ? undefined : JSON.stringify(body),
    };
    let { response, result } = await fetchWorkspace(path, options);
    if (method !== 'GET' && response.status === 400 && result.code === 'csrf_failed') {
        if (headers['X-CSRFToken'] === csrf) {
            csrfRefresh ??= request('/csrf-token').then(({ csrf_token }) => {
                csrf = csrf_token;
            }).finally(() => {
                csrfRefresh = null;
            });
            await csrfRefresh;
        }
        headers['X-CSRFToken'] = csrf;
        ({ response, result } = await fetchWorkspace(path, options));
    }
    if (!response.ok) throw new Error(result.error || 'Redo could not complete this request.');
    return result;
}

async function fetchWorkspace(path, options) {
    const response = await fetch('/workspace' + path, options);
    try {
        return { response, result: await response.json() };
    } catch {
        throw new Error(response.status === 400 ? 'Reload Redo and try again.' : 'Redo could not load this request.');
    }
}

Vue.createApp({
    delimiters: ['[[', ']]'],
    data() {
        return {
            statuses, openStatuses, colors, changeLabels,
            shortcutKey: /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘' : 'Ctrl',
            projects: [], project: null, tasks: [], chats: [], chat: null,
            desktopThreads: [], desktopLoading: false, desktopError: '', desktopRequest: 0,
            chatQuery: '', openingChat: false, desktopSyncing: false,
            responseGroups: null,
            tab: 'tasks', chatBackTab: 'chats', query: '', filter: '',
            loading: true, loadError: '', llm: null,
            requestId: 0, navigationId: 0, timer: null, polling: false,
            unreadCompletions: [], syncingCompletions: false,
            modal: null, folderBrowser: null, busy: false, sidebarOpen: false, runningTask: null,
            savingTaskStatus: {},
            reply: '', sending: false, toastMessage: '', toastError: false, toastTimer: null,
            followup: null, pageVisible: !document.hidden,
            showJumpToBottom: false,
        };
    },
    computed: {
        followupMessageId() {
            if (!this.llm?.suggest_followups || this.chat?.state !== 'idle' || this.chat.desktop_active ||
                this.sending || this.reply || !this.pageVisible) return null;
            const last = this.chat.messages.at(-1);
            return last?.role === 'assistant' && last.text.trim() ? last.id : null;
        },
        suggestedQuestion() {
            return this.followupMessageId === this.followup?.id ? this.followup.text : '';
        },
        desktopLink() {
            return this.project?.codex_project_id ? this.project.id + '/' + this.project.codex_project_id : '';
        },
        projectChats() {
            const desktop = new Map(this.desktopThreads.map(thread => [thread.id, thread]));
            const local = this.chats.map(chat => {
                const thread = desktop.get(chat.codex_thread_id);
                if (!thread) return chat;
                desktop.delete(thread.id);
                return Date.parse(thread.updated_at) > Date.parse(chat.updated_at)
                    ? { ...chat, title: thread.title, updated_at: thread.updated_at } : chat;
            });
            return [...local, ...desktop.values()].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
        },
        visibleChats() {
            const query = this.chatQuery.trim().toLowerCase();
            return this.projectChats.filter(item => item.title.toLowerCase().includes(query));
        },
        selectedDesktopProject() {
            return this.modal?.desktopProjects?.find(item => item.id === this.modal.data.codex_project_id);
        },
        unreadChatIds() {
            return new Set(this.unreadCompletions.map(item => item.chat_id));
        },
        unreadProjectIds() {
            return new Set(this.unreadCompletions.map(item => item.project_id));
        },
        defaultProvider() {
            return this.llm?.provider || 'codex';
        },
        defaultProviderInfo() {
            return this.llm?.providers.find(provider => provider.id === this.defaultProvider);
        },
        counts() {
            const counts = Object.fromEntries(statuses.map(status => [status.id, 0]));
            for (const task of this.tasks) counts[task.status]++;
            return counts;
        },
        tasksInView() {
            const closed = this.tab === 'closed';
            return this.tasks.filter(task => (task.status === 'closed') === closed);
        },
        visibleTasks() {
            const query = this.query.trim().toLowerCase();
            return this.tasksInView.filter(task =>
                (!this.filter || task.status === this.filter) &&
                [task.title, task.description, task.chat_title].some(text => text?.toLowerCase().includes(query))
            );
        },
        linkableChats() {
            return this.chats.filter(item => !item.task_id || item.task_id === this.modal?.id);
        },
        linkedTask() {
            return this.taskFor(this.chat?.task_id);
        },
        showingResponses() {
            return this.tab === 'responses' && !this.chat;
        },
        chatBackLabel() {
            return {
                tasks: 'To-do list', chats: 'Project chats', closed: 'Closed tasks', responses: 'Task responses',
            }[this.chatBackTab];
        },
        detailTask() {
            return this.modal?.type === 'task-details' ? this.taskFor(this.modal.id) || this.modal.data : null;
        },
        chatEffortLabel() {
            const effort = this.chat?.effort;
            if (effort == null) return 'Default effort';
            const label = this.effortLabel(effort);
            return typeof effort === 'boolean' ? label : label + ' effort';
        },
        changesByMessage() {
            const groups = new Map();
            for (const changeSet of this.chat.change_sets.slice().reverse()) {
                const messageId = changeSet.message_id ?? null;
                if (!groups.has(messageId)) groups.set(messageId, []);
                groups.get(messageId).push(changeSet);
            }
            return groups;
        },
        effortOptions() {
            const modal = this.modal;
            if (modal?.type !== 'llm') return [];
            const { provider, models } = modal.data;
            if (provider === 'ollama') return modal.ollamaEffortOptions;
            const selected = modal.modelOptions.find(model => models[provider]
                ? model.id === models[provider]
                : model.is_default);
            return selected?.efforts ?? this.llm.providers.find(item => item.id === provider)?.efforts ?? [];
        },
        modalTitle() {
            if (this.folderBrowser) return 'Choose a folder';
            if (this.modal.type === 'project') {
                if (this.modal.afterSave) return 'Set the project folder';
                return this.modal.id ? 'Project settings' : 'New project';
            }
            if (this.modal.type === 'task') return this.modal.id ? 'Edit task' : 'Add task';
            if (this.modal.type === 'task-list') return 'Add multiple tasks';
            if (this.modal.type === 'task-details') return 'Task details';
            if (this.modal.type === 'delete-task') return 'Delete task?';
            if (this.modal.type === 'llm') return 'LLM settings';
            if (this.modal.type === 'diff') return 'File diff';
            return this.modal.type === 'chat' ? 'New chat' : 'Search workspace';
        },
        searchResults() {
            const query = this.modal?.query?.trim().toLowerCase() || '';
            return [
                ...this.tasks.map(task => ({ ...task, type: 'task' })),
                ...this.projectChats.map(chat => ({ ...chat, type: 'chat' })),
            ].filter(item => item.title.toLowerCase().includes(query) ||
                item.description?.toLowerCase().includes(query)).slice(0, 10);
        },
    },
    watch: {
        followupMessageId(id, previous, onCleanup) {
            if (!id || id === this.followup?.id) return;
            const timer = window.setTimeout(() => this.loadFollowup(id), 400);
            onCleanup(() => window.clearTimeout(timer));
        },
        suggestedQuestion(text) {
            if (text && !this.showJumpToBottom) {
                this.$nextTick(() => this.$refs.chatEnd?.scrollIntoView({ block: 'end' }));
            }
        },
        desktopLink() {
            this.desktopThreads = [];
            this.desktopError = '';
            if (this.chat) this.chat.desktop_active = false;
            this.loadDesktopThreads();
        },
        'project.id'() {
            this.chatQuery = '';
        },
        tab() {
            this.updatePageTitle();
        },
        unreadCompletions() {
            this.updatePageTitle();
        },
        'chat.unread_completion_id': {
            flush: 'post',
            handler(completionId) {
                if (completionId) this.syncTaskCompletions();
            },
        },
        'chat.id': {
            flush: 'post',
            handler(_id, _previousId, onCleanup) {
                this.showJumpToBottom = false;
                const end = this.$refs.chatEnd;
                if (!end) return;
                const observer = new IntersectionObserver(([entry]) => {
                    this.showJumpToBottom = !entry.isIntersecting;
                });
                observer.observe(end);
                onCleanup(() => observer.disconnect());
            },
        },
    },
    mounted() {
        this.readLocation();
        this.syncTaskCompletions();
        window.addEventListener('popstate', this.readLocation);
        window.addEventListener('keydown', this.handleShortcut);
        window.addEventListener('focus', this.syncTaskCompletions);
        document.addEventListener('visibilitychange', this.syncTaskCompletions);
        window.addEventListener('focus', this.syncDesktop);
        document.addEventListener('visibilitychange', this.syncDesktop);
        document.addEventListener('visibilitychange', this.updateVisibility);
        this.timer = window.setInterval(async () => {
            this.syncDesktop();
            await this.poll();
            this.syncTaskCompletions();
        }, 5000);
    },
    beforeUnmount() {
        window.removeEventListener('popstate', this.readLocation);
        window.removeEventListener('keydown', this.handleShortcut);
        window.removeEventListener('focus', this.syncTaskCompletions);
        document.removeEventListener('visibilitychange', this.syncTaskCompletions);
        window.removeEventListener('focus', this.syncDesktop);
        document.removeEventListener('visibilitychange', this.syncDesktop);
        document.removeEventListener('visibilitychange', this.updateVisibility);
        window.clearInterval(this.timer);
        window.clearTimeout(this.toastTimer);
        document.title = workspaceTitle;
    },
    methods: {
        providerLabel(id = this.defaultProvider) {
            return this.llm?.providers.find(provider => provider.id === id)?.label || 'Codex';
        },
        effortLabel(value) {
            if (typeof value === 'boolean') return value ? 'Thinking on' : 'Thinking off';
            return value === 'xhigh' ? 'Extra high' : value.charAt(0).toUpperCase() + value.slice(1);
        },
        statusLabel(id) {
            return statuses.find(status => status.id === id)?.label;
        },
        taskFor(id) {
            return this.tasks.find(task => task.id === id);
        },
        formatDate(value) {
            const date = new Date(value);
            return (date.getFullYear() === new Date().getFullYear() ? shortDate : datedYear).format(date);
        },
        fullDate(value) {
            return new Date(value).toLocaleString();
        },
        updatePageTitle() {
            const title = this.tab === 'responses' ? 'Redo — Task responses' : workspaceTitle;
            const count = this.unreadCompletions.length;
            document.title = count ? `(${count}) ${title}` : title;
        },
        async refresh(id = this.project?.id) {
            const requestId = ++this.requestId;
            const params = new URLSearchParams();
            if (id) params.set('project', id);
            if (this.showingResponses) params.set('view', 'responses');
            try {
                const state = await request(params.size ? '?' + params : '');
                if (requestId !== this.requestId) return false;
                this.projects = state.projects;
                this.project = state.project;
                this.tasks = state.tasks;
                this.chats = state.chats;
                this.llm = state.llm;
                if (state.response_groups) this.responseGroups = state.response_groups;
                this.loadError = '';
                return true;
            } catch (error) {
                if (requestId === this.requestId) this.loadError = error.message;
                return false;
            } finally {
                if (requestId === this.requestId) this.loading = false;
            }
        },
        async readLocation() {
            const params = new URLSearchParams(location.search);
            const navigationId = ++this.navigationId;
            this.loading = true;
            this.chat = null;
            this.filter = '';
            this.query = '';
            const view = params.get('view');
            if (location.pathname === responsesPath) this.tab = 'responses';
            else this.tab = view === 'chats' || view === 'closed' ? view : 'tasks';
            if (!await this.refresh(params.get('project')) || navigationId !== this.navigationId) return;
            const chatId = Number(params.get('chat'));
            if (this.chats.some(item => item.id === chatId)) await this.openChat(chatId, false);
        },
        writeLocation() {
            const params = new URLSearchParams();
            if (this.project) params.set('project', this.project.id);
            if (this.tab === 'chats' || this.tab === 'closed') params.set('view', this.tab);
            if (this.chat) params.set('chat', this.chat.id);
            const path = this.tab === 'responses' ? responsesPath : '/';
            const next = path + (params.size ? '?' + params : '');
            if (next !== location.pathname + location.search) history.pushState(null, '', next);
        },
        responseChatUrl(projectId, chatId) {
            return responsesPath + '?' + new URLSearchParams({ project: projectId, chat: chatId });
        },
        async selectProject(id) {
            const navigationId = ++this.navigationId;
            this.loading = true;
            this.sidebarOpen = false;
            this.chat = null;
            this.tab = 'tasks';
            this.filter = '';
            this.query = '';
            if (await this.refresh(id) && navigationId === this.navigationId) {
                this.writeLocation();
                window.scrollTo(0, 0);
            }
        },
        showTab(tab) {
            this.navigationId++;
            if (this.tab !== tab && (this.tab === 'closed' || tab === 'closed')) {
                this.filter = '';
                this.query = '';
            }
            this.tab = tab;
            this.chat = null;
            this.reply = '';
            this.sidebarOpen = false;
            this.writeLocation();
            if (tab === 'chats' && !this.desktopLoading) this.loadDesktopThreads();
            if (this.showingResponses) {
                this.loading = true;
                this.refresh();
                this.$nextTick(() => this.$refs.responseHeading?.focus({ preventScroll: true }));
            }
            window.scrollTo(0, 0);
        },
        syncDesktop() {
            if (!this.desktopLink || document.hidden || this.loading || this.openingChat ||
                this.sending || this.desktopSyncing || this.showingResponses) return;
            return this.loadDesktopThreads(true);
        },
        async loadDesktopThreads(background = false) {
            const requestId = ++this.desktopRequest;
            this.desktopSyncing = Boolean(this.desktopLink);
            this.desktopLoading = this.desktopSyncing && !background;
            if (!this.desktopLink) return;
            const path = '/projects/' + this.project.id + '/codex/';
            const chat = this.chat;
            const navigationId = this.navigationId;
            const syncChat = background && chat?.codex_thread_id && chat.state !== 'running' &&
                chat.codex_project_id === this.project.codex_project_id;
            try {
                const result = syncChat
                    ? await request(path + 'sync', 'POST', { chat_id: chat.id, revision: chat.desktopRevision })
                    : { threads: await request(path + 'threads') };
                if (requestId !== this.desktopRequest) return;
                this.desktopThreads = result.threads;
                this.desktopError = '';
                if (!syncChat || navigationId !== this.navigationId || this.chat !== chat || this.sending) return;
                if (result.unavailable) {
                    this.desktopError = 'This chat is unavailable in the linked project. Showing the saved copy.';
                    chat.desktop_active = false;
                    return;
                }
                const followEnd = !this.showJumpToBottom && result.chat?.messages.length > chat.messages.length;
                if (result.chat) {
                    this.chat = result.chat;
                    const summary = this.chats.find(item => item.id === chat.id);
                    if (summary) Object.assign(summary, {
                        title: result.chat.title, updated_at: result.chat.updated_at, state: result.chat.state,
                    });
                }
                this.chat.desktopRevision = result.revision;
                this.chat.desktop_active = result.active;
                if (followEnd) this.$nextTick(() => this.$refs.chatEnd?.scrollIntoView({ block: 'end' }));
            } catch (error) {
                if (requestId === this.desktopRequest) this.desktopError = error.message;
            } finally {
                if (requestId === this.desktopRequest) {
                    this.desktopLoading = false;
                    this.desktopSyncing = false;
                }
            }
        },
        async openChat(id, updateLocation = true) {
            const navigationId = ++this.navigationId;
            this.openingChat = true;
            try {
                const local = this.chats.find(item => item.id === id);
                const threadId = typeof id === 'string' ? id : local?.codex_thread_id;
                let chat;
                if (threadId && this.desktopLink && local?.state !== 'running' &&
                    (!local || local.codex_project_id === this.project.codex_project_id)) {
                    try {
                        chat = await request('/projects/' + this.project.id + '/codex/threads/' + threadId, 'POST');
                    } catch (error) {
                        if (!local) throw error;
                        if (navigationId === this.navigationId) this.notify(error.message, true);
                    }
                    if (navigationId !== this.navigationId) return;
                    if (chat) await this.refresh();
                }
                chat ??= await request('/chats/' + id);
                if (navigationId !== this.navigationId) return;
                if (this.chat?.id !== chat.id) {
                    this.reply = '';
                    window.scrollTo(0, 0);
                }
                this.chatBackTab = this.tab;
                this.chat = chat;
                this.sidebarOpen = false;
                if (updateLocation) this.writeLocation();
            } catch (error) {
                if (navigationId === this.navigationId) this.notify(error.message, true);
            } finally {
                this.openingChat = false;
            }
        },
        jumpToBottom(event) {
            if (event.detail === 0) {
                const composer = this.$refs.composerInput;
                const focusTarget = composer && !composer.disabled ? composer : this.$refs.chatMessages;
                focusTarget.focus({ preventScroll: true });
            }
            window.scrollTo({
                top: document.scrollingElement.scrollHeight,
                behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
            });
        },
        async syncTaskCompletions() {
            if (this.syncingCompletions) return;
            this.syncingCompletions = true;
            const chat = this.chat;
            const completionId = chat?.unread_completion_id;
            try {
                if (completionId && !document.hidden && document.hasFocus()) {
                    this.unreadCompletions = await request('/chats/' + chat.id + '/completion/seen', 'POST', {
                        completion_id: completionId,
                    });
                    chat.unread_completion_id = null;
                } else {
                    this.unreadCompletions = await request('/task-completions');
                }
            } catch {
                // Keep the last count and retry on the next poll.
            } finally {
                this.syncingCompletions = false;
            }
        },
        async poll() {
            if (this.polling || this.loading) return;
            const chatId = this.chat?.id;
            const navigationId = this.navigationId;
            if (!this.showingResponses && this.chat?.state !== 'running' &&
                !this.chats.some(item => item.state === 'running')) return;
            this.polling = true;
            try {
                if (this.chat?.state === 'running') {
                    const state = await request('/chats/' + chatId);
                    if (this.chat?.id !== chatId || navigationId !== this.navigationId) return;
                    this.chat = state;
                    if (state.state !== 'running') await this.refresh();
                } else {
                    await this.refresh();
                }
            } catch {
                // Keep the open conversation visible while a temporary connection error clears.
            } finally {
                this.polling = false;
            }
        },
        async changeStatus(task, status, control) {
            if (this.savingTaskStatus[task.id]) return;
            const previousStatus = task.status;
            this.savingTaskStatus[task.id] = true;
            try {
                const saved = await request('/tasks/' + task.id, 'PATCH', { status });
                const current = this.taskFor(saved.id);
                if (current) Object.assign(current, saved);
                if (saved.status === 'closed') this.notify('Task moved to Closed tasks');
                else if (previousStatus === 'closed') this.notify('Task reopened');
            } catch (error) {
                const currentStatus = this.taskFor(task.id)?.status ?? previousStatus;
                if (control?.type === 'checkbox') control.checked = currentStatus === 'closed';
                else if (control) control.value = currentStatus;
                this.notify(error.message, true);
            } finally {
                delete this.savingTaskStatus[task.id];
            }
        },
        openDiff(file, files) {
            this.setModal({ type: 'diff', chatId: this.chat.id, files });
            this.loadDiff(file);
        },
        async loadDiff(file) {
            const modal = this.modal;
            modal.file = file;
            modal.rows = [];
            modal.error = '';
            modal.loading = true;
            try {
                const diff = await request('/chats/' + modal.chatId + '/changes/' + file.id);
                if (this.modal === modal && modal.file.id === file.id) modal.rows = diffRows(diff.patch);
            } catch (error) {
                if (this.modal === modal && modal.file.id === file.id) modal.error = error.message;
            } finally {
                if (this.modal === modal && modal.file.id === file.id) modal.loading = false;
            }
        },
        setModal(modal) {
            this.modal = { error: '', ...modal };
            if (!this.$refs.dialog.open) this.$refs.dialog.showModal();
            this.$nextTick(() => this.$refs.dialog.querySelector('[data-focus]')?.focus());
        },
        dismissDialog() {
            this.$refs.dialog.close();
            this.modal = null;
            this.folderBrowser = null;
        },
        closeDialog() {
            if (!this.$refs.dialog.open) {
                this.modal = null;
                this.folderBrowser = null;
            }
        },
        cancelDialog(event) {
            if (this.busy || this.folderBrowser) event.preventDefault();
            if (this.folderBrowser) this.closeFolderBrowser();
        },
        closeDialogPanel() {
            if (this.folderBrowser) this.closeFolderBrowser();
            else this.dismissDialog();
        },
        async editProject(project = null, afterSave = null) {
            this.setModal({
                type: 'project', id: project?.id, afterSave,
                desktopProjects: [], discovering: true, desktopError: '',
                data: project ? { ...project } : { name: '', description: '', directory: '', color: 'pine', codex_project_id: null },
            });
            const modal = this.modal;
            try {
                modal.desktopProjects = await request('/codex/projects');
            } catch (error) {
                modal.desktopError = error.message;
            } finally {
                modal.discovering = false;
            }
        },
        chooseDesktopProject() {
            const selected = this.selectedDesktopProject;
            if (!selected) return;
            const data = this.modal.data;
            if (!data.name.trim() || data.name === this.modal.autoName) {
                data.name = this.modal.autoName = selected.name.slice(0, 100);
            }
            if (!data.directory || data.directory === this.modal.autoDirectory) {
                data.directory = this.modal.autoDirectory = selected.roots[0] || '';
            }
        },
        async openFolderBrowser() {
            const picker = window.webkit?.messageHandlers?.redoFolder;
            if (picker) {
                const modal = this.modal;
                try {
                    const path = await picker.postMessage(modal.data.directory);
                    if (path && this.modal === modal) {
                        modal.data.directory = path;
                        modal.error = '';
                    }
                    return;
                } catch {
                    // Fall back to Redo's folder browser if the desktop picker is unavailable.
                    if (this.modal !== modal) return;
                }
            }
            this.folderBrowser = { current: null, loading: false, error: '', requestId: 0, hidden: false };
            this.loadFolder(this.modal.data.directory);
        },
        async loadFolder(path = '', focusList = true) {
            const browser = this.folderBrowser;
            const requestId = ++browser.requestId;
            browser.loading = true;
            browser.error = '';
            browser.path = path;
            const params = new URLSearchParams({ path, hidden: browser.hidden ? '1' : '0' });
            try {
                const directory = await request('/folders?' + params);
                if (browser !== this.folderBrowser || requestId !== browser.requestId) return;
                browser.current = directory;
                browser.path = directory.path;
            } catch (error) {
                if (browser === this.folderBrowser && requestId === browser.requestId) browser.error = error.message;
            } finally {
                if (browser === this.folderBrowser && requestId === browser.requestId) {
                    browser.loading = false;
                    this.$nextTick(() => {
                        const breadcrumbs = this.$refs.folderBreadcrumbs;
                        if (breadcrumbs) breadcrumbs.scrollLeft = breadcrumbs.scrollWidth;
                        if (focusList) this.$refs.folderList?.focus();
                    });
                }
            }
        },
        useFolder() {
            const directory = this.folderBrowser?.current;
            if (!directory || this.folderBrowser.loading) return;
            this.modal.data.directory = directory.path;
            this.modal.error = '';
            this.closeFolderBrowser();
        },
        closeFolderBrowser() {
            this.folderBrowser = null;
            this.$nextTick(() => this.$refs.browseFoldersButton?.focus());
        },
        editTask(task = null) {
            this.setModal({
                type: 'task', id: task?.id,
                data: task ? { ...task } : { title: '', description: '', status: 'created', chat_id: null },
            });
        },
        openTaskList(text = this.modal.text ?? this.modal.data.title) {
            this.setModal({ type: 'task-list', data: this.modal.data, text });
        },
        pasteTaskList(event) {
            if (this.modal.id || this.busy) return;
            const text = event.clipboardData.getData('text/plain');
            if (!/[\r\n]/.test(text.trim()) && !/^\s*(?:\\?[-*+]\s+)?\[[ xX]\]/.test(text)) return;
            event.preventDefault();
            const { value, selectionStart, selectionEnd } = event.target;
            this.openTaskList(value.slice(0, selectionStart) + text + value.slice(selectionEnd));
        },
        viewTask(task) {
            this.setModal({ type: 'task-details', id: task.id, data: task });
        },
        confirmTaskDeletion(task) {
            const { id, title, created_at } = task;
            this.setModal({ type: 'delete-task', data: { id, title, created_at } });
        },
        async deleteTask() {
            if (this.busy) return;
            const modal = this.modal;
            const { id, created_at } = modal.data;
            this.busy = true;
            try {
                const params = new URLSearchParams({ created_at });
                await request('/tasks/' + id + '?' + params, 'DELETE');
                this.tasks = this.tasks.filter(task => task.id !== id || task.created_at !== created_at);
                this.dismissDialog();
                await this.refresh();
                this.notify('Task deleted');
            } catch (error) {
                modal.error = error.message;
            } finally {
                this.busy = false;
            }
        },
        openTaskChat(chatId) {
            this.dismissDialog();
            this.openChat(chatId);
        },
        returnToTaskList() {
            if (this.modal) this.dismissDialog();
            this.showTab('tasks');
            this.$nextTick(() => this.$refs.taskListTab?.focus({ preventScroll: true }));
        },
        openSearch() {
            this.setModal({ type: 'search', query: '' });
        },
        openLLMSettings() {
            const { provider, models, efforts, ollama_url, suggest_followups } = this.llm;
            this.setModal({
                type: 'llm', data: { provider, models: { ...models }, efforts: { ...efforts }, ollama_url, suggest_followups },
                modelOptions: [], modelNotice: '', modelError: '', modelRequest: 0,
                loadingModels: false, customModel: false, ollamaEffortOptions: [],
                effortError: '', effortRequest: 0, loadingEfforts: false,
            });
            this.refreshLLMModels();
        },
        invalidateModelCatalog() {
            const modal = this.modal;
            modal.modelRequest++;
            modal.modelOptions = [];
            modal.modelNotice = '';
            modal.modelError = '';
            modal.loadingModels = false;
            this.invalidateOllamaEfforts();
        },
        changeModelProvider() {
            this.invalidateModelCatalog();
            this.modal.customModel = false;
            this.modal.error = '';
            this.refreshLLMModels();
        },
        changeLLMModel() {
            const { provider, efforts } = this.modal.data;
            efforts[provider] = null;
            this.invalidateOllamaEfforts();
            this.loadOllamaEfforts();
        },
        refreshLLMModels() {
            this.loadProviderModels();
            this.loadOllamaEfforts();
        },
        async loadProviderModels() {
            const modal = this.modal;
            if (modal.loadingModels) return;
            const { provider, ollama_url } = modal.data;
            if (provider === 'ollama' && !ollama_url) return;
            const requestId = ++modal.modelRequest;
            const isCurrent = () => this.modal === modal && modal.modelRequest === requestId;
            modal.loadingModels = true;
            modal.modelNotice = '';
            modal.modelError = '';
            try {
                const { models, notice } = await request('/llm/models', 'POST', { provider, ollama_url });
                if (!isCurrent()) return;
                modal.modelOptions = models;
                if (provider === 'ollama' && !modal.data.models.ollama && models.length === 1 && !modal.customModel) {
                    modal.data.models.ollama = models[0].id;
                    this.changeLLMModel();
                } else if (provider !== 'ollama') {
                    this.clearUnsupportedEffort();
                }
                modal.modelNotice = notice || (models.length
                    ? `${models.length} model${models.length === 1 ? '' : 's'} available.`
                    : 'No models found.');
            } catch (error) {
                if (isCurrent()) modal.modelError = error.message;
            } finally {
                if (isCurrent()) modal.loadingModels = false;
            }
        },
        invalidateOllamaEfforts() {
            const modal = this.modal;
            modal.effortRequest++;
            modal.ollamaEffortOptions = [];
            modal.effortError = '';
            modal.loadingEfforts = false;
        },
        async loadOllamaEfforts() {
            const modal = this.modal;
            const { provider, ollama_url, models } = modal.data;
            if (provider !== 'ollama' || !ollama_url || !models.ollama || modal.loadingEfforts) return;
            const requestId = ++modal.effortRequest;
            const isCurrent = () => this.modal === modal && modal.effortRequest === requestId;
            modal.loadingEfforts = true;
            modal.effortError = '';
            try {
                const { efforts } = await request('/llm/ollama/efforts', 'POST', { ollama_url, model: models.ollama });
                if (!isCurrent()) return;
                modal.ollamaEffortOptions = efforts;
                this.clearUnsupportedEffort();
            } catch (error) {
                if (isCurrent()) modal.effortError = error.message;
            } finally {
                if (isCurrent()) modal.loadingEfforts = false;
            }
        },
        clearUnsupportedEffort() {
            const { provider, efforts } = this.modal.data;
            if (efforts[provider] != null && !this.effortOptions.includes(efforts[provider])) {
                efforts[provider] = null;
            }
        },
        async saveLLMSettings() {
            if (this.busy) return;
            const modal = this.modal;
            this.busy = true;
            try {
                this.llm = await request('/llm/settings', 'PATCH', modal.data);
                this.dismissDialog();
                this.notify('LLM settings saved');
            } catch (error) {
                modal.error = error.message;
            } finally {
                this.busy = false;
            }
        },
        openResult(item) {
            if (item.type === 'task') {
                this.editTask(item);
            } else {
                this.dismissDialog();
                this.openChat(item.id);
            }
        },
        handleShortcut(event) {
            if ((!event.metaKey && !event.ctrlKey) || event.altKey || event.shiftKey || this.modal) return;
            if (event.key.toLowerCase() === 'k') {
                event.preventDefault();
                this.openSearch();
            } else if (event.key.toLowerCase() === 'j' && this.project) {
                event.preventDefault();
                this.startChat();
            }
        },
        async saveProject() {
            if (this.busy) return;
            const modal = this.modal;
            this.busy = true;
            try {
                const path = '/projects' + (modal.id ? '/' + modal.id : '');
                const project = await request(path, modal.id ? 'PATCH' : 'POST', modal.data);
                this.dismissDialog();
                if (modal.id) await this.refresh(project.id);
                else await this.selectProject(project.id);
                if (modal.afterSave?.task) {
                    await this.runTask(modal.afterSave.task);
                } else if (modal.afterSave?.chat) {
                    this.startChat();
                } else {
                    this.notify(modal.id ? 'Project updated' : 'Project created');
                }
            } catch (error) {
                modal.error = error.message;
            } finally {
                this.busy = false;
            }
        },
        async saveTask() {
            if (this.busy) return;
            const modal = this.modal;
            this.busy = true;
            try {
                const path = modal.id ? '/tasks/' + modal.id : '/projects/' + this.project.id + '/tasks';
                let message = modal.id ? 'Task updated' : 'Task added';
                if (modal.type === 'task-list') {
                    const { added, skipped } = await request(path + '/bulk', 'POST', { text: modal.text });
                    message = added + (added === 1 ? ' task added' : ' tasks added');
                    if (skipped) message += ' · ' + skipped + ' checked ' + (skipped === 1 ? 'item' : 'items') + ' skipped';
                } else {
                    await request(path, modal.id ? 'PATCH' : 'POST', modal.data);
                }
                this.dismissDialog();
                if (!modal.id) {
                    this.filter = '';
                    this.query = '';
                }
                await this.refresh();
                if (this.chat) this.chat = await request('/chats/' + this.chat.id);
                this.notify(message);
            } catch (error) {
                if (this.modal === modal) modal.error = error.message;
                else this.notify(error.message, true);
            } finally {
                this.busy = false;
            }
        },
        async runTask(task) {
            if (this.runningTask !== null) return;
            if (this.defaultProvider !== 'ollama' && !this.project.directory) {
                this.editProject(this.project, { task });
                return;
            }
            this.runningTask = task.id;
            const navigationId = this.navigationId;
            try {
                const chat = await request('/tasks/' + task.id + '/run', 'POST');
                if (navigationId !== this.navigationId) return;
                await this.refresh();
                if (navigationId === this.navigationId) await this.openChat(chat.id);
            } catch (error) {
                this.notify(error.message, true);
            } finally {
                this.runningTask = null;
            }
        },
        startChat() {
            if (!this.project) return;
            if (this.defaultProvider !== 'ollama' && !this.project.directory) {
                this.editProject(this.project, { chat: true });
                return;
            }
            this.setModal({ type: 'chat', data: { prompt: '' } });
        },
        async createChat() {
            if (this.busy) return;
            const modal = this.modal;
            this.busy = true;
            try {
                const chat = await request('/projects/' + this.project.id + '/chats', 'POST', modal.data);
                this.dismissDialog();
                this.tab = 'chats';
                await this.refresh();
                await this.openChat(chat.id);
            } catch (error) {
                modal.error = error.message;
            } finally {
                this.busy = false;
            }
        },
        updateVisibility() {
            this.pageVisible = !document.hidden;
        },
        async loadFollowup(id) {
            if (id !== this.followupMessageId) return;
            this.followup = { id, text: '' };
            const current = this.followup;
            try {
                const path = '/chats/' + this.chat.id + '/messages/' + id + '/suggestion';
                const result = await request(path, 'POST');
                if (this.followup === current) current.text = result.suggestion || '';
            } catch {
                // A missing suggestion should never interrupt the conversation.
            }
        },
        useFollowup() {
            if (!this.suggestedQuestion) return;
            this.reply = this.suggestedQuestion;
            this.$nextTick(() => this.$refs.composerInput?.focus());
        },
        async sendMessage(retry = false) {
            if (!this.chat || this.sending || this.chat.state === 'running' || this.chat.desktop_active) return;
            if (!retry && !this.reply.trim()) return;
            const id = this.chat.id;
            this.sending = true;
            try {
                await request('/chats/' + id + '/messages', 'POST', retry ? { retry: true } : { prompt: this.reply });
                if (this.chat?.id !== id) return;
                if (!retry) this.reply = '';
                const chat = await request('/chats/' + id);
                if (this.chat?.id === id) {
                    this.chat = chat;
                    await this.refresh();
                }
            } catch (error) {
                this.notify(error.message, true);
                if (this.chat?.id === id && this.chat.codex_project_id) this.loadDesktopThreads(true);
            } finally {
                this.sending = false;
            }
        },
        notify(message, error = false) {
            this.toastMessage = message;
            this.toastError = error;
            window.clearTimeout(this.toastTimer);
            this.toastTimer = window.setTimeout(() => { this.toastMessage = ''; }, error ? 8000 : 3500);
        },
    },
}).mount('#redo');
