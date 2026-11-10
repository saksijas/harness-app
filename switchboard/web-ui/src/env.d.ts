/** package.json "version", replaced at build time (vite.config.ts `define`). */
declare const __APP_VERSION__: string;
// 075 Task 2: this build's id (vite.config.ts `define`; "dev" outside `vite build`),
// the same one dist/version.json carries.
declare const __BUILD_ID__: string;
