const DB_TABLE_ORDER = ['queue', 'users', 'skate_inventory'];
const DB_TAIL_TABLES = ['payments'];

function orderDbTables(rawTables, preferredOrder = DB_TABLE_ORDER) {
    const byName = new Map(rawTables.map(t => [t.name, t]));
    const ordered = [];
    const seen = new Set();

    for (const name of preferredOrder) {
        if (byName.has(name) && !seen.has(name)) {
            ordered.push(byName.get(name))
            seen.add(name);
        }
    }

    for (const t of rawTables) {
        if (!seen.has(t.name) && !DB_TAIL_TABLES.includes(t.name)) {
            ordered.push(t);
            seen.add(t.name);
        }
    }

    for (const name of DB_TAIL_TABLES) {
        if (byName.has(name) && !seen.has(name)) {
            ordered.push(byName.get(name));
            seen.add(name);
        }
    }

    return ordered;
}

function dbAdmin() {
    return {
        ...scrollTopMixin(),
        dialect: '',
        tables: [],
        activeTable: null,
        rows: [],
        page: 1,
        limit: 50,
        totalRows: 0,
        totalPages: 1,
        search: '',
        loading: false,
        rowsRequestSeq: 0,
        sqlRequestSeq: 0,
        editingRow: null,
        editingPk: null,
        editForm: {},
        toast: {message: '', type: 'success'},

        // SQL Query mode state
        mode: 'search',
        sqlQuery: 'SELECT * FROM queue ORDER BY id DESC LIMIT 200;',
        sqlReadOnly: false,
        sqlRunning: false,
        isCustomQueryResult: false,
        sqlTruncated: false,
        allSqlRows: [],

        get rangeLabel() {return getPageRangeLabel(this.totalRows, this.page, this.limit);},
        get visiblePages() {return getVisiblePages(this.page, this.totalPages);},

        notify(message, type = 'success') {
            this.toast = {message, type};
            setTimeout(() => {if (this.toast.message === message) this.toast.message = '';}, 4000);
        },

        async init() {
            await this.loadTables();
            if (this.tables.length > 0) {await this.selectTable(this.tables[0].name);}
        },

        setMode(nextMode) {
            this.mode = nextMode;
            if (nextMode === 'search') {
                this.sqlRequestSeq++;
                this.isCustomQueryResult = false;
                this.sqlTruncated = false;
                this.allSqlRows = [];
                if (this.activeTable && this.activeTable.name !== 'SQL результат') {
                    void this.loadRows()
                } else if (this.tables.length > 0) {void this.selectTable(this.tables[0].name);}
            }
        },

        async loadTables() {
            try {
                const res = await fetch('/api/db/tables', {credentials: 'same-origin'});
                if (res.ok) {
                    const data = await res.json();
                    this.dialect = data.dialect || '';
                    const rawTables = data.tables || [];
                    this.tables = orderDbTables(rawTables);
                    if (this.activeTable && !this.isCustomQueryResult) {
                        this.activeTable = this.tables.find(t => t.name === this.activeTable.name) || null;
                    }
                } else {
                    let detail = `HTTP ${res.status}`;
                    try {
                        const err = await res.json();
                        if (err.detail) detail = err.detail;
                    } catch (_) {}
                    this.notify(`Не вдалося завантажити таблиці: ${detail}`, 'error');
                }
            } catch (e) {this.notify(`Помилка мережі: ${e.message}`, 'error');}
        },

        async selectTable(name) {
            this.sqlRequestSeq++;
            this.isCustomQueryResult = false;
            this.sqlTruncated = false;
            this.allSqlRows = [];
            this.activeTable = this.tables.find(t => t.name === name) || null;
            this.page = 1;
            this.search = '';
            await this.loadRows();
        },

        async changeLimit() {
            const parsed = Number(this.limit);
            if (!Number.isFinite(parsed) || parsed <= 0) {this.limit = 50} else if (parsed > 200) {this.limit = 200} else {this.limit = parsed}
            this.totalPages = getTotalPages(this.totalRows, this.limit);
            await this.goToPage(1);
        },

        async goToPage(targetPage) {
            const maxP = getTotalPages(this.totalRows, this.limit);
            this.page = clampPage(targetPage, maxP);
            this.totalPages = maxP;
            if (this.isCustomQueryResult) {
                this.rows = getPageSlice(this.allSqlRows, this.page, this.limit)
                return
            }
            await this.loadRows();
        },

        async loadRows() {
            if (!this.activeTable || this.isCustomQueryResult) return;
            const safeLimit = Math.min(Math.max(Number(this.limit) || 50, 1), 200);
            if (this.limit !== safeLimit) this.limit = safeLimit;

            const reqSeq = ++this.rowsRequestSeq;
            const reqTable = this.activeTable.name;
            const reqSearch = this.search;
            this.loading = true;
            try {
                const params = new URLSearchParams({page: this.page, limit: safeLimit, search: reqSearch});
                const res = await fetch(`/api/db/tables/${encodeURIComponent(reqTable)}/rows?${params}`, {credentials: 'same-origin'});
                if (
                    reqSeq !== this.rowsRequestSeq ||
                    this.isCustomQueryResult ||
                    this.activeTable?.name !== reqTable ||
                    this.search !== reqSearch
                ) {return;}
                if (res.ok) {
                    const data = await res.json();
                    if (
                        reqSeq !== this.rowsRequestSeq ||
                        this.isCustomQueryResult ||
                        this.activeTable?.name !== reqTable ||
                        this.search !== reqSearch
                    ) {return;}
                    this.rows = data.rows;
                    this.totalRows = data.total;
                    this.totalPages = data.pages || getTotalPages(this.totalRows, this.limit);
                } else {
                    const err = await res.json();
                    this.notify(err.detail || 'Помилка завантаження', 'error');
                }
            } catch (e) {
                if (reqSeq === this.rowsRequestSeq) {this.notify(`Помилка мережі: ${e.message}`, 'error')}
            } finally {if (reqSeq === this.rowsRequestSeq) {this.loading = false}}
        },

        async runSql() {
            if (!this.sqlQuery.trim()) return;
            const reqSeq = ++this.sqlRequestSeq;
            const reqMode = this.mode;
            this.sqlRunning = true;
            this.loading = true;
            try {
                const res = await fetch('/api/db/query', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({sql: this.sqlQuery, read_only: this.sqlReadOnly}),
                });
                const data = await res.json();
                if (reqSeq !== this.sqlRequestSeq || this.mode !== 'sql' || reqMode !== 'sql') {return;}
                if (!res.ok) {
                    this.notify(data.detail || 'Помилка виконання SQL', 'error');
                } else if (data.kind === 'rows') {
                    this.rowsRequestSeq++;
                    this.isCustomQueryResult = true;
                    this.sqlTruncated = Boolean(data.truncated);
                    this.activeTable = {name: 'SQL результат', columns: data.columns || []};
                    this.allSqlRows = data.rows || [];
                    this.totalRows = this.allSqlRows.length;
                    this.page = 1;
                    this.totalPages = getTotalPages(this.totalRows, this.limit);
                    this.rows = getPageSlice(this.allSqlRows, this.page, this.limit);
                    if (this.sqlTruncated) {
                        this.notify(
                            `Отримано рядків: ${this.totalRows} (результат обрізано сервером — додайте LIMIT/OFFSET або уточніть запит)`,
                            'error',
                        );
                    } else {this.notify(`Отримано рядків: ${this.totalRows}`);}
                } else {
                    this.sqlTruncated = false;
                    this.notify(data.message || 'Запит виконано');
                    await this.loadTables();
                    if (reqSeq === this.sqlRequestSeq && this.mode === 'sql' && this.activeTable && !this.isCustomQueryResult) {await this.loadRows()}
                }
            } catch (e) {
                if (reqSeq === this.sqlRequestSeq && this.mode === 'sql') {this.notify(`Помилка мережі: ${e.message}`, 'error')}
            } finally {
                if (reqSeq === this.sqlRequestSeq) {
                    this.sqlRunning = false
                    this.loading = false
                }
            }
        },

        getRowPk(row) {
            const pkCol = this.activeTable?.columns.find(c => c.primary_key);
            return pkCol ? row[pkCol.name] : JSON.stringify(row);
        },

        decodeEscapedUnicode(str) {
            if (typeof str !== 'string' || !str.includes('\\u')) return str;
            return str.replace(/\\u([0-9a-fA-F]{4})/g, (_, hex) => String.fromCharCode(parseInt(hex, 16)));
        },

        formatCellDisplay(val) {
            if (val === null || val === undefined) return '';
            if (Array.isArray(val)) {return val.map(item => this.formatCellDisplay(item)).join(', ');}
            if (typeof val === 'object') {return this.decodeEscapedUnicode(JSON.stringify(val));}
            return this.decodeEscapedUnicode(String(val));
        },

        formatForInput(val) {
            if (val === null || val === undefined) return '';
            if (typeof val === 'object') return JSON.stringify(val);
            return String(val);
        },

        openEdit(row) {
            this.editingRow = row;
            this.editingPk = this.getRowPk(row);
            this.editForm = {};
            for (const col of this.activeTable.columns) {this.editForm[col.name] = this.formatForInput(row[col.name]);}
        },

        async saveEdit() {
            const payload = {};
            for (const col of this.activeTable.columns) {
                if (col.primary_key) continue;
                const orig = this.formatForInput(this.editingRow[col.name]);
                if (this.editForm[col.name] !== orig) {
                    let val = this.editForm[col.name];
                    if (col.is_json && val.trim() !== '') {try {val = JSON.parse(val)} catch (_) {}}
                    payload[col.name] = val;
                }
            }

            const res = await fetch(`/api/db/tables/${this.activeTable.name}/rows/${encodeURIComponent(this.editingPk)}`, {
                method: 'PATCH',
                credentials: 'same-origin',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify(payload),
            });

            if (res.ok) {
                this.editingRow = null;
                this.notify('Рядок оновлено');
                await this.loadRows();
            } else {
                const err = await res.json();
                this.notify(err.detail || 'Помилка збереження', 'error');
            }
        },

        async confirmDelete(row) {
            const pk = this.getRowPk(row);
            if (!confirm(`Видалити рядок #${pk} з таблиці "${this.activeTable.name}"?`)) return;

            const res = await fetch(`/api/db/tables/${this.activeTable.name}/rows/${encodeURIComponent(pk)}`, {
                method: 'DELETE',
                credentials: 'same-origin',
            });

            if (res.ok) {
                this.notify(`Рядок #${pk} видалено`);
                await this.loadRows();
                await this.loadTables();
            } else {
                const err = await res.json();
                this.notify(err.detail || 'Помилка видалення', 'error');
            }
        },
    };
}
