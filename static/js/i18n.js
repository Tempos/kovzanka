(function () {
    const STORAGE_KEY = "kovzanka_lang";
    const COOKIE_NAME = "kovzanka_lang";
    const SUPPORTED = ["uk", "en"];
    const DEFAULT_LOCALE = "uk";

    function normalize(lang) {
        if (!lang) return null;
        const lower = String(lang).toLowerCase().split(/[-_]/)[0];
        return SUPPORTED.includes(lower) ? lower : null;
    }

    function readCookie(name) {
        const match = document.cookie.match(new RegExp(`(?:^|; )${name}=([^;]*)`));
        if (!match) return null;
        try {
            return decodeURIComponent(match[1]);
        } catch (e) {return match[1];}
    }

    function writeCookie(name, value, maxAgeSeconds = 60 * 60 * 24 * 365) {
        const secure = window.location.protocol === "https:" ? "; Secure" : "";
        document.cookie = `${name}=${encodeURIComponent(value)}; Path=/; Max-Age=${maxAgeSeconds}; SameSite=Lax${secure}`;
    }

    function getInitialLocale() {
        const params = new URLSearchParams(window.location.search);
        const fromUrl = normalize(params.get("lang"));
        if (fromUrl) return {locale: fromUrl, fromQuery: true};

        const fromCookie = normalize(readCookie(COOKIE_NAME));
        if (fromCookie) return {locale: fromCookie, fromQuery: false};

        try {
            const fromStorage = normalize(localStorage.getItem(STORAGE_KEY));
            if (fromStorage) return {locale: fromStorage, fromQuery: false};
        } catch (e) {}

        const fromNav = normalize(navigator.language);
        return {locale: fromNav || DEFAULT_LOCALE, fromQuery: false};
    }

    function lookup(catalog, key) {
        return key.split(".").reduce((acc, part) => (acc && acc[part] !== undefined ? acc[part] : undefined), catalog);
    }

    function interpolate(template, params = {}) {
        return String(template).replace(/\{(\w+)\}/g, (_, k) =>
            params[k] !== undefined ? String(params[k]) : `{${k}}`,
        );
    }

    let loadSeq = 0;
    let alpineStoreRef = null;

    function syncStore(locale, ready) {
        if (!alpineStoreRef) return;
        alpineStoreRef.locale = locale;
        alpineStoreRef.ready = ready;
    }

    const initial = getInitialLocale();

    const api = {
        locale: initial.locale,
        supported: SUPPORTED,
        catalog: {},
        ready: false,

        async load(locale, {persist = true} = {}) {
            const target = normalize(locale) || DEFAULT_LOCALE;
            const seq = ++loadSeq;

            try {
                const resp = await fetch(`/api/i18n/${encodeURIComponent(target)}.json`, {cache: "no-store"});
                if (!resp.ok) return this.catalog;
                const nextCatalog = await resp.json();

                // Ignore responses superseded by a newer locale selection.
                if (seq !== loadSeq) return this.catalog;

                this.catalog = nextCatalog;
                this.locale = target;
                this.ready = true;

                if (persist) {
                    try {localStorage.setItem(STORAGE_KEY, target)} catch (e) {}
                    writeCookie(COOKIE_NAME, target);
                }

                document.documentElement.lang = target;
                syncStore(target, true);
                window.dispatchEvent(new CustomEvent("kovzanka:locale-changed", {detail: {locale: target}}));
                return this.catalog;
            } catch (e) {return this.catalog;}
        },

        t(key, params = {}) {
            const found = lookup(this.catalog, key);
            if (typeof found !== "string") return key;
            return interpolate(found, params);
        },

        formatNumber(value, options = {}) {
            const intlLocale = this.locale === "uk" ? "uk-UA" : "en-US";
            return new Intl.NumberFormat(intlLocale, options).format(value);
        },

        formatTime(dateInput, options = {hour: "2-digit", minute: "2-digit"}) {
            const intlLocale = this.locale === "uk" ? "uk-UA" : "en-US";
            const d = dateInput instanceof Date ? dateInput : new Date(dateInput);
            return new Intl.DateTimeFormat(intlLocale, options).format(d);
        },
    };

    window.KovzankaI18n = api;

    // Persist ?lang= immediately so subsequent pages without ?lang= keep it.
    void api.load(api.locale, {persist: initial.fromQuery});

    document.addEventListener("alpine:init", () => {
        const store = {
            locale: api.locale,
            ready: api.ready,
            t(key, params) {
                // Reading this.locale registers Alpine dependency tracking for reactive re-renders.
                void this.locale;
                return api.t(key, params);
            },
            async setLocale(lang) {await api.load(lang, {persist: true});},
            async toggleLocale() {
                const next = this.locale === "uk" ? "en" : "uk";
                await this.setLocale(next);
            },
        };

        window.Alpine.store("i18n", store);
        alpineStoreRef = window.Alpine.store("i18n");
        syncStore(api.locale, api.ready);

        window.Alpine.magic("t", () => (key, params) => {
            const s = window.Alpine?.store?.("i18n");
            if (s) void s.locale;
            return api.t(key, params);
        });
    });
})();