(function () {
    const STORAGE_KEY = "kovzanka_lang";
    const SUPPORTED = ["uk", "en"];
    const DEFAULT_LOCALE = "uk";

    function normalize(lang) {
        if (!lang) return null;
        const lower = String(lang).toLowerCase().split(/[-_]/)[0];
        return SUPPORTED.includes(lower) ? lower : null;
    }

    function getInitialLocale() {
        const params = new URLSearchParams(window.location.search);
        const fromUrl = normalize(params.get("lang"));
        if (fromUrl) return fromUrl;

        const fromStorage = normalize(localStorage.getItem(STORAGE_KEY));
        if (fromStorage) return fromStorage;

        const fromNav = normalize(navigator.language);
        return fromNav || DEFAULT_LOCALE;
    }

    function lookup(catalog, key) {
        return key.split(".").reduce((acc, part) => (acc && acc[part] !== undefined ? acc[part] : undefined), catalog);
    }

    function interpolate(template, params = {}) {
        return String(template).replace(/\{(\w+)\}/g, (_, k) =>
            params[k] !== undefined ? String(params[k]) : `{${k}}`,
        );
    }

    window.KovzankaI18n = {
        locale: getInitialLocale(),
        supported: SUPPORTED,
        catalog: {},

        async load(locale) {
            const target = normalize(locale) || DEFAULT_LOCALE;
            const resp = await fetch(`/api/i18n/${encodeURIComponent(target)}.json`);
            if (!resp.ok) return this.catalog;
            this.catalog = await resp.json();
            this.locale = target;
            localStorage.setItem(STORAGE_KEY, target);
            document.documentElement.lang = target;
            window.dispatchEvent(new CustomEvent("kovzanka:locale-changed", {detail: {locale: target}}));
            return this.catalog;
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

    document.addEventListener("alpine:init", () => {
        window.Alpine.magic("t", () => (key, params) => window.KovzankaI18n.t(key, params));
        window.Alpine.store("i18n", {
            locale: window.KovzankaI18n.locale,
            async setLocale(lang) {
                await window.KovzankaI18n.load(lang);
                this.locale = window.KovzankaI18n.locale;
            },
            async toggleLocale() {
                console.log("toggleLocale called, current:", this.locale);
                const next = this.locale === "uk" ? "en" : "uk";
                await this.setLocale(next);
                console.log("toggleLocale finished, new:", this.locale);
            },
        });
    });
})();