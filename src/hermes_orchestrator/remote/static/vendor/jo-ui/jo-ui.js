var ut=`/* \u2500\u2500\u2500 Preflight adapted for Shadow DOM \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */
/*
  Mirrors global.css but scoped to :host. Custom properties inherit across
  the shadow boundary so --jo-* tokens set on :root are available here.
*/

:host {
  box-sizing: border-box;
  margin: 0;
  padding: 0;
  line-height: 1.5;
  -webkit-text-size-adjust: 100%;
  tab-size: 4;
  font-family: var(
    --jo-font,
    'Inter Variable',
    ui-sans-serif,
    system-ui,
    sans-serif,
    'Apple Color Emoji',
    'Segoe UI Emoji',
    'Segoe UI Symbol',
    'Noto Color Emoji'
  );
  font-feature-settings: normal;
  font-variation-settings: normal;
  -webkit-tap-highlight-color: transparent;
  color: var(--jo-fg, hsl(0 0% 0%));
}

*,
::after,
::before {
  box-sizing: inherit;
  margin: 0;
  padding: 0;
  border: 0 solid;
}

/* Headings */

h1,
h2,
h3,
h4,
h5,
h6 {
  font-size: inherit;
  font-weight: inherit;
}

/* Links */

a {
  color: inherit;
  -webkit-text-decoration: inherit;
  text-decoration: inherit;
}

b,
strong {
  font-weight: bolder;
}

/* Monospace */

code,
kbd,
samp,
pre {
  font-family:
    ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', 'Courier New',
    monospace;
  font-feature-settings: normal;
  font-variation-settings: normal;
  font-size: 1em;
}

small {
  font-size: 80%;
}

sub,
sup {
  font-size: 75%;
  line-height: 0;
  position: relative;
  vertical-align: baseline;
}

sub {
  bottom: -0.25em;
}
sup {
  top: -0.5em;
}

/* Tables */

table {
  text-indent: 0;
  border-color: inherit;
  border-collapse: collapse;
}

progress {
  vertical-align: baseline;
}

summary {
  display: list-item;
}

/* Lists */

ol,
ul,
menu {
  list-style: none;
}

/* Media */

img,
svg,
video,
canvas,
audio,
iframe,
embed,
object {
  display: block;
  vertical-align: middle;
}

img,
video {
  max-width: 100%;
  height: auto;
}

/* Form elements */

button,
input,
select,
optgroup,
textarea,
::file-selector-button {
  font: inherit;
  font-feature-settings: inherit;
  font-variation-settings: inherit;
  letter-spacing: inherit;
  color: inherit;
  border-radius: 0;
  background-color: transparent;
  opacity: 1;
}

::placeholder {
  opacity: 1;
}

@supports (not (-webkit-appearance: -apple-pay-button)) or (contain-intrinsic-size: 1px) {
  ::placeholder {
    color: color-mix(in oklab, currentcolor 50%, transparent);
  }
}

textarea {
  resize: vertical;
}

::-webkit-search-decoration {
  -webkit-appearance: none;
}

:-moz-ui-invalid {
  box-shadow: none;
}

button,
input:where([type='button'], [type='reset'], [type='submit']),
::file-selector-button {
  appearance: button;
}

::-webkit-inner-spin-button,
::-webkit-outer-spin-button {
  height: auto;
}

/* Focus ring using our success-border token */

:host(:focus-visible),
:focus-visible {
  outline: 2px solid var(--jo-success-border, hsl(110 76% 44%));
  outline-offset: 2px;
}

[hidden]:where(:not([hidden='until-found'])) {
  display: none !important;
}
`;var ct=new CSSStyleSheet;ct.replaceSync(ut);function i(){return ct}var pt=new WeakSet;function l(r){pt.has(r)||(document.adoptedStyleSheets=[...document.adoptedStyleSheets,r],pt.add(r))}var mt=`:host {
  position: fixed;
  inset: 0;
  pointer-events: none;
  z-index: 9999;
  display: block;
}

.stack {
  position: absolute;
  display: flex;
  flex-direction: column;
  gap: var(--spacing-1);
  padding: var(--spacing-3);
  pointer-events: none;
}

.stack > * {
  pointer-events: auto;
}

.stack[data-position='top-center'] {
  top: 0;
  left: 50%;
  transform: translateX(-50%);
}

.stack[data-position='top-left'] {
  top: 0;
  left: 0;
}

.stack[data-position='top-right'] {
  top: 0;
  right: 0;
}

.stack[data-position='bottom-center'] {
  bottom: 0;
  left: 50%;
  transform: translateX(-50%);
  flex-direction: column-reverse;
}

.stack[data-position='bottom-left'] {
  bottom: 0;
  left: 0;
  flex-direction: column-reverse;
}

.stack[data-position='bottom-right'] {
  bottom: 0;
  right: 0;
  flex-direction: column-reverse;
}

.live {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  clip-path: inset(50%);
  white-space: nowrap;
  border: 0;
  padding: 0;
  margin: -1px;
}
`;var ve=[["path",{d:"M12 5v14"}],["path",{d:"m19 12-7 7-7-7"}]];var we=[["path",{d:"m12 19-7-7 7-7"}],["path",{d:"M19 12H5"}]];var Se=[["path",{d:"M5 12h14"}],["path",{d:"m12 5 7 7-7 7"}]];var Ce=[["path",{d:"m5 12 7-7 7 7"}],["path",{d:"M12 19V5"}]];var ye=[["path",{d:"M4 13c3.5-2 8-2 10 2a5.5 5.5 0 0 1 8 5"}],["path",{d:"M5.15 17.89c5.52-1.52 8.65-6.89 7-12C11.55 4 11.5 2 13 2c3.22 0 5 5.5 5 8 0 6.5-4.2 12-10.49 12C5.11 22 2 22 2 20c0-1.5 1.14-1.55 3.15-2.11Z"}]];var ke=[["path",{d:"M10.268 21a2 2 0 0 0 3.464 0"}],["path",{d:"M3.262 15.326A1 1 0 0 0 4 17h16a1 1 0 0 0 .74-1.673C19.41 13.956 18 12.499 18 8A6 6 0 0 0 6 8c0 4.499-1.411 5.956-2.738 7.326"}]];var je=[["path",{d:"M6 12h9a4 4 0 0 1 0 8H7a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h7a4 4 0 0 1 0 8"}]];var Ae=[["path",{d:"M20 6 9 17l-5-5"}]];var Ee=[["path",{d:"m6 9 6 6 6-6"}]];var Me=[["path",{d:"m9 18 6-6-6-6"}]];var ie=[["circle",{cx:"12",cy:"12",r:"10"}],["line",{x1:"12",x2:"12",y1:"8",y2:"12"}],["line",{x1:"12",x2:"12.01",y1:"16",y2:"16"}]];var le=[["path",{d:"M21.801 10A10 10 0 1 1 17 3.335"}],["path",{d:"m9 11 3 3L22 4"}]];var Le=[["circle",{cx:"12",cy:"12",r:"10"}],["circle",{cx:"12",cy:"12",r:"1"}]];var ne=[["circle",{cx:"12",cy:"12",r:"10"}],["path",{d:"m15 9-6 6"}],["path",{d:"m9 9 6 6"}]];var Te=[["circle",{cx:"12",cy:"12",r:"10"}],["path",{d:"M12 6v6l4 2"}]];var ze=[["path",{d:"M14 3a1 1 0 0 1 1 1v5a1 1 0 0 1-1 1"}],["path",{d:"M19 3a1 1 0 0 1 1 1v5a1 1 0 0 1-1 1"}],["path",{d:"m7 15 3 3"}],["path",{d:"m7 21 3-3H5a2 2 0 0 1-2-2v-2"}],["rect",{x:"14",y:"14",width:"7",height:"7",rx:"1"}],["rect",{x:"3",y:"3",width:"7",height:"7",rx:"1"}]];var Pe=[["path",{d:"M12 15V3"}],["path",{d:"M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"}],["path",{d:"m7 10 5 5 5-5"}]];var de=[["circle",{cx:"12",cy:"12",r:"1"}],["circle",{cx:"19",cy:"12",r:"1"}],["circle",{cx:"5",cy:"12",r:"1"}]];var He=[["path",{d:"M15 3h6v6"}],["path",{d:"M10 14 21 3"}],["path",{d:"M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"}]];var De=[["path",{d:"M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706l3.588 3.588A2.4 2.4 0 0 1 20 8v12a2 2 0 0 1-2 2z"}],["path",{d:"M14 2v5a1 1 0 0 0 1 1h5"}],["path",{d:"M10 9H8"}],["path",{d:"M16 13H8"}],["path",{d:"M16 17H8"}]];var fe=[["path",{d:"M10 20a1 1 0 0 0 .553.895l2 1A1 1 0 0 0 14 21v-7a2 2 0 0 1 .517-1.341L21.74 4.67A1 1 0 0 0 21 3H3a1 1 0 0 0-.742 1.67l7.225 7.989A2 2 0 0 1 10 14z"}]];var ue=[["path",{d:"M15 21v-8a1 1 0 0 0-1-1h-4a1 1 0 0 0-1 1v8"}],["path",{d:"M3 10a2 2 0 0 1 .709-1.528l7-6a2 2 0 0 1 2.582 0l7 6A2 2 0 0 1 21 10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"}]];var Ne=[["polyline",{points:"22 12 16 12 14 15 10 15 8 12 2 12"}],["path",{d:"M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"}]];var Re=[["circle",{cx:"12",cy:"12",r:"10"}],["path",{d:"M12 16v-4"}],["path",{d:"M12 8h.01"}]];var Fe=[["line",{x1:"19",x2:"10",y1:"4",y2:"4"}],["line",{x1:"14",x2:"5",y1:"20",y2:"20"}],["line",{x1:"15",x2:"9",y1:"4",y2:"20"}]];var Be=[["rect",{width:"7",height:"9",x:"3",y:"3",rx:"1"}],["rect",{width:"7",height:"5",x:"14",y:"3",rx:"1"}],["rect",{width:"7",height:"9",x:"14",y:"12",rx:"1"}],["rect",{width:"7",height:"5",x:"3",y:"16",rx:"1"}]];var Oe=[["rect",{width:"7",height:"7",x:"3",y:"3",rx:"1"}],["rect",{width:"7",height:"7",x:"3",y:"14",rx:"1"}],["path",{d:"M14 4h7"}],["path",{d:"M14 9h7"}],["path",{d:"M14 15h7"}],["path",{d:"M14 20h7"}]];var pe=[["path",{d:"M21 12a9 9 0 1 1-6.219-8.56"}]];var qe=[["rect",{width:"18",height:"11",x:"3",y:"11",rx:"2",ry:"2"}],["path",{d:"M7 11V7a5 5 0 0 1 10 0v4"}]];var Ie=[["path",{d:"M5 12h14"}]];var Ve=[["path",{d:"M20.985 12.486a9 9 0 1 1-9.473-9.472c.405-.022.617.46.402.803a6 6 0 0 0 8.268 8.268c.344-.215.825-.004.803.401"}]];var Ue=[["path",{d:"M12.586 12.586 19 19"}],["path",{d:"M3.688 3.037a.497.497 0 0 0-.651.651l6.5 15.999a.501.501 0 0 0 .947-.062l1.569-6.083a2 2 0 0 1 1.448-1.479l6.124-1.579a.5.5 0 0 0 .063-.947z"}]];var ce=[["path",{d:"M10 2v2"}],["path",{d:"M14 2v4"}],["path",{d:"M17 2a1 1 0 0 1 1 1v9H6V3a1 1 0 0 1 1-1z"}],["path",{d:"M6 12a1 1 0 0 0-1 1v1a2 2 0 0 0 2 2h2a1 1 0 0 1 1 1v2.9a2 2 0 1 0 4 0V17a1 1 0 0 1 1-1h2a2 2 0 0 0 2-2v-1a1 1 0 0 0-1-1"}]];var Je=[["path",{d:"M12 22a1 1 0 0 1 0-20 10 9 0 0 1 10 9 5 5 0 0 1-5 5h-2.25a1.75 1.75 0 0 0-1.4 2.8l.3.4a1.75 1.75 0 0 1-1.4 2.8z"}],["circle",{cx:"13.5",cy:"6.5",r:".5",fill:"currentColor"}],["circle",{cx:"17.5",cy:"10.5",r:".5",fill:"currentColor"}],["circle",{cx:"6.5",cy:"12.5",r:".5",fill:"currentColor"}],["circle",{cx:"8.5",cy:"7.5",r:".5",fill:"currentColor"}]];var We=[["path",{d:"M5 12h14"}],["path",{d:"M12 5v14"}]];var me=[["rect",{width:"18",height:"18",x:"3",y:"3",rx:"2"}],["path",{d:"M21 9H3"}],["path",{d:"M21 15H3"}]];var Ge=[["path",{d:"m21 21-4.34-4.34"}],["circle",{cx:"11",cy:"11",r:"8"}]];var Ze=[["path",{d:"M8.3 10a.7.7 0 0 1-.626-1.079L11.4 3a.7.7 0 0 1 1.198-.043L16.3 8.9a.7.7 0 0 1-.572 1.1Z"}],["rect",{x:"3",y:"14",width:"7",height:"7",rx:"1"}],["circle",{cx:"17.5",cy:"17.5",r:"3.5"}]];var Xe=[["path",{d:"M9.671 4.136a2.34 2.34 0 0 1 4.659 0 2.34 2.34 0 0 0 3.319 1.915 2.34 2.34 0 0 1 2.33 4.033 2.34 2.34 0 0 0 0 3.831 2.34 2.34 0 0 1-2.33 4.033 2.34 2.34 0 0 0-3.319 1.915 2.34 2.34 0 0 1-4.659 0 2.34 2.34 0 0 0-3.32-1.915 2.34 2.34 0 0 1-2.33-4.033 2.34 2.34 0 0 0 0-3.831A2.34 2.34 0 0 1 6.35 6.051a2.34 2.34 0 0 0 3.319-1.915"}],["circle",{cx:"12",cy:"12",r:"3"}]];var he=[["rect",{width:"18",height:"18",x:"3",y:"3",rx:"2"}],["path",{d:"m9 12 2 2 4-4"}]];var c=[["path",{d:"M12 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"}],["path",{d:"M18.375 2.625a1 1 0 0 1 3 3l-9.013 9.014a2 2 0 0 1-.853.505l-2.873.84a.5.5 0 0 1-.62-.62l.84-2.873a2 2 0 0 1 .506-.852z"}]];var Ke=[["path",{d:"M4 10c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h4c1.1 0 2 .9 2 2"}],["path",{d:"M10 16c-1.1 0-2-.9-2-2v-4c0-1.1.9-2 2-2h4c1.1 0 2 .9 2 2"}],["rect",{width:"8",height:"8",x:"14",y:"14",rx:"2"}]];var _e=[["rect",{width:"18",height:"18",x:"3",y:"3",rx:"2"}]];var Qe=[["path",{d:"M16 4H9a3 3 0 0 0-2.83 4"}],["path",{d:"M14 12a4 4 0 0 1 0 8H6"}],["line",{x1:"4",x2:"20",y1:"12",y2:"12"}]];var $e=[["circle",{cx:"12",cy:"12",r:"4"}],["path",{d:"M12 2v2"}],["path",{d:"M12 20v2"}],["path",{d:"m4.93 4.93 1.41 1.41"}],["path",{d:"m17.66 17.66 1.41 1.41"}],["path",{d:"M2 12h2"}],["path",{d:"M20 12h2"}],["path",{d:"m6.34 17.66-1.41 1.41"}],["path",{d:"m19.07 4.93-1.41 1.41"}]];var Ye=[["path",{d:"M12.586 2.586A2 2 0 0 0 11.172 2H4a2 2 0 0 0-2 2v7.172a2 2 0 0 0 .586 1.414l8.704 8.704a2.426 2.426 0 0 0 3.42 0l6.58-6.58a2.426 2.426 0 0 0 0-3.42z"}],["circle",{cx:"7.5",cy:"7.5",r:".5",fill:"currentColor"}]];var et=[["path",{d:"M12 20h-1a2 2 0 0 1-2-2 2 2 0 0 1-2 2H6"}],["path",{d:"M13 8h7a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2h-7"}],["path",{d:"M5 16H4a2 2 0 0 1-2-2v-4a2 2 0 0 1 2-2h1"}],["path",{d:"M6 4h1a2 2 0 0 1 2 2 2 2 0 0 1 2-2h1"}],["path",{d:"M9 6v12"}]];var tt=[["circle",{cx:"15",cy:"12",r:"3"}],["rect",{width:"20",height:"14",x:"2",y:"5",rx:"7"}]];var m=[["path",{d:"m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"}],["path",{d:"M12 9v4"}],["path",{d:"M12 17h.01"}]];var at=[["path",{d:"M12 4v16"}],["path",{d:"M4 7V5a1 1 0 0 1 1-1h14a1 1 0 0 1 1 1v2"}],["path",{d:"M9 20h6"}]];var ot=[["path",{d:"M6 4v6a6 6 0 0 0 12 0V4"}],["line",{x1:"4",x2:"20",y1:"20",y2:"20"}]];var rt=[["path",{d:"M12 3v12"}],["path",{d:"m17 8-5-5-5 5"}],["path",{d:"M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"}]];var st=[["path",{d:"M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"}],["circle",{cx:"12",cy:"7",r:"4"}]];var it=[["path",{d:"M18 6 6 18"}],["path",{d:"m6 6 12 12"}]];var ht={"alert-circle":ie,"alert-triangle":m,"arrow-down":ve,"arrow-left":we,"arrow-right":Se,"arrow-up":Ce,banana:ye,bell:ke,bold:je,check:Ae,"check-circle":le,"chevron-down":Ee,"chevron-right":Me,"circle-dot":Le,clock:Te,combine:ze,download:Pe,ellipsis:de,"external-link":He,"file-text":De,filter:fe,home:ue,info:Re,inbox:Ne,italic:Fe,"layout-dashboard":Be,"layout-list":Oe,"loader-circle":pe,lock:qe,minus:Ie,moon:Ve,"mouse-pointer":Ue,"paintbrush-vertical":ce,palette:Je,plus:We,"rows-3":me,search:Ge,settings:Xe,shapes:Ze,square:_e,"square-check":he,"square-pen":c,"square-stack":Ke,strikethrough:Qe,sun:$e,tag:Ye,"text-cursor-input":et,"toggle-right":tt,"triangle-alert":m,type:at,underline:ot,upload:rt,user:st,x:it,"x-circle":ne};var xt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12.8659 3.00017L22.3922 19.5002C22.6684 19.9785 22.5045 20.5901 22.0262 20.8662C21.8742 20.954 21.7017 21.0002 21.5262 21.0002H2.47363C1.92135 21.0002 1.47363 20.5525 1.47363 20.0002C1.47363 19.8246 1.51984 19.6522 1.60761 19.5002L11.1339 3.00017C11.41 2.52187 12.0216 2.358 12.4999 2.63414C12.6519 2.72191 12.7782 2.84815 12.8659 3.00017ZM10.9999 16.0002V18.0002H12.9999V16.0002H10.9999ZM10.9999 9.00017V14.0002H12.9999V9.00017H10.9999Z"></path></svg>';var gt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2C17.52 2 22 6.48 22 12C22 17.52 17.52 22 12 22C6.48 22 2 17.52 2 12C2 6.48 6.48 2 12 2ZM13 12V8H11V12H8L12 16L16 12H13Z"></path></svg>';var bt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2C17.52 2 22 6.48 22 12C22 17.52 17.52 22 12 22C6.48 22 2 17.52 2 12C2 6.48 6.48 2 12 2ZM12 11V8L8 12L12 16V13H16V11H12Z"></path></svg>';var vt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2C17.52 2 22 6.48 22 12C22 17.52 17.52 22 12 22C6.48 22 2 17.52 2 12C2 6.48 6.48 2 12 2ZM12 11H8V13H12V16L16 12L12 8V11Z"></path></svg>';var wt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 2C17.52 2 22 6.48 22 12C22 17.52 17.52 22 12 22C6.48 22 2 17.52 2 12C2 6.48 6.48 2 12 2ZM13 12H16L12 8L8 12H11V16H13V12Z"></path></svg>';var St='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M9 19H12V12.9416L8 9.45402L4 12.9416V19H7V15H9V19ZM21 21H3C2.44772 21 2 20.5523 2 20V12.4868C2 12.1978 2.12501 11.9229 2.34282 11.733L6 8.54435V4C6 3.44772 6.44772 3 7 3H21C21.5523 3 22 3.44772 22 4V20C22 20.5523 21.5523 21 21 21ZM16 11V13H18V11H16ZM16 15V17H18V15H16ZM16 7V9H18V7H16ZM12 7V9H14V7H12Z"></path></svg>';var Ct='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 22C17.5228 22 22 17.5228 22 12C22 6.47715 17.5228 2 12 2C6.47715 2 2 6.47715 2 12C2 17.5228 6.47715 22 12 22ZM17.4571 9.45711L11 15.9142L6.79289 11.7071L8.20711 10.2929L11 13.0858L16.0429 8.04289L17.4571 9.45711Z"></path></svg>';var yt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 22C6.47715 22 2 17.5228 2 12C2 6.47715 6.47715 2 12 2C17.5228 2 22 6.47715 22 12C22 17.5228 17.5228 22 12 22ZM11 15V17H13V15H11ZM11 7V13H13V7H11Z"></path></svg>';var kt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 22C6.47715 22 2 17.5228 2 12C2 6.47715 6.47715 2 12 2C17.5228 2 22 6.47715 22 12C22 17.5228 17.5228 22 12 22ZM7 11V13H17V11H7Z"></path></svg>';var jt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M3 3H21C21.5523 3 22 3.44772 22 4V20C22 20.5523 21.5523 21 21 21H3C2.44772 21 2 20.5523 2 20V4C2 3.44772 2.44772 3 3 3ZM12.0606 11.6829L5.64722 6.2377L4.35278 7.7623L12.0731 14.3171L19.6544 7.75616L18.3456 6.24384L12.0606 11.6829Z"></path></svg>';var At='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M13.3414 4C13.1203 4.62556 13 5.29873 13 6C13 9.31371 15.6863 12 19 12C19.7013 12 20.3744 11.8797 21 11.6586V21C21 21.5523 20.5523 22 20 22H4C3.44772 22 3 21.5523 3 21V5C3 4.44772 3.44772 4 4 4H13.3414ZM19 10C16.7909 10 15 8.20914 15 6C15 3.79086 16.7909 2 19 2C21.2091 2 23 3.79086 23 6C23 8.20914 21.2091 10 19 10Z"></path></svg>';var Et='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12.8589 2H11.1411C9.12721 2 8.04724 2.27848 7.06946 2.8014C6.09169 3.32432 5.32432 4.09169 4.8014 5.06946C4.27848 6.04724 4 7.12721 4 9.14111V14.8589C4 16.8728 4.27848 17.9528 4.8014 18.9305C5.32432 19.9083 6.09169 20.6757 7.06946 21.1986C8.04724 21.7215 9.12721 22 11.1411 22H12.8589C14.8728 22 15.9528 21.7215 16.9305 21.1986C17.9083 20.6757 18.6757 19.9083 19.1986 18.9305C19.7215 17.9528 20 16.8728 20 14.8589V9.14111C20 7.12721 19.7215 6.04724 19.1986 5.06946C18.6757 4.09169 17.9083 3.32432 16.9305 2.8014C15.9528 2.27848 14.8728 2 12.8589 2ZM11 11V6H13V11H11ZM7.75781 13.758L9.17203 12.3438L12.0005 15.1722L14.8289 12.3438L16.2431 13.758L12.0005 18.0006L7.75781 13.758Z"></path></svg>';var Mt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M12 1L20.2169 2.82598C20.6745 2.92766 21 3.33347 21 3.80217V13.7889C21 15.795 19.9974 17.6684 18.3282 18.7812L12 23L5.6718 18.7812C4.00261 17.6684 3 15.795 3 13.7889V3.80217C3 3.33347 3.32553 2.92766 3.78307 2.82598L12 1ZM16.4524 8.22183L11.5019 13.1709L8.67421 10.3431L7.25999 11.7574L11.5026 16L17.8666 9.63604L16.4524 8.22183Z"></path></svg>';var Lt='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor"><path d="M6.50488 2H17.5049C17.8196 2 18.116 2.14819 18.3049 2.4L21.0049 6V21C21.0049 21.5523 20.5572 22 20.0049 22H4.00488C3.4526 22 3.00488 21.5523 3.00488 21V6L5.70488 2.4C5.89374 2.14819 6.19013 2 6.50488 2ZM18.5049 6L17.0049 4H7.00488L5.50488 6H18.5049ZM9.00488 10H7.00488V12C7.00488 14.7614 9.24346 17 12.0049 17C14.7663 17 17.0049 14.7614 17.0049 12V10H15.0049V12C15.0049 13.6569 13.6617 15 12.0049 15C10.348 15 9.00488 13.6569 9.00488 12V10Z"></path></svg>';var Tt={"alert-fill":xt,"arrow-down-circle-fill":gt,"arrow-left-circle-fill":bt,"arrow-right-circle-fill":vt,"arrow-up-circle-fill":wt,"building-community-filled":St,"checkbox-circle-fill":Ct,"error-warning-fill":yt,"indeterminate-circle-fill":kt,"mail-fill":jt,"notification-badge-fill":At,"scroll-to-bottom-fill":Et,"shield-check-fill":Mt,"shopping-bag-3-fill":Lt};function Go(r,e){let t=document.createElementNS("http://www.w3.org/2000/svg","svg");t.setAttribute("xmlns","http://www.w3.org/2000/svg"),t.setAttribute("width",e),t.setAttribute("height",e),t.setAttribute("viewBox","0 0 24 24"),t.setAttribute("fill","none"),t.setAttribute("stroke","currentColor"),t.setAttribute("stroke-width","2"),t.setAttribute("stroke-linecap","round"),t.setAttribute("stroke-linejoin","round"),t.setAttribute("aria-hidden","true");for(let[a,o]of r){let s=document.createElementNS("http://www.w3.org/2000/svg",a);for(let[n,f]of Object.entries(o))f!==void 0&&s.setAttribute(n,String(f));t.appendChild(s)}return t}function Zo(r,e){let a=new DOMParser().parseFromString(r,"text/html").body.querySelector("svg");return a?(a.setAttribute("width",e),a.setAttribute("height",e),a.hasAttribute("aria-hidden")||a.setAttribute("aria-hidden","true"),a):null}var h=class extends HTMLElement{static tagName="jo-icon";static observedAttributes=["name","size"];#o;constructor(){super(),this.#o=this.attachShadow({mode:"open"});let e=document.createElement("style");e.textContent=":host { display: contents; } svg { width: var(--jo-icon-size); height: var(--jo-icon-size); }",this.#o.appendChild(e)}connectedCallback(){this.#e()}attributeChangedCallback(){this.#e()}#e(){let e=this.getAttribute("name")??"",t=this.getAttribute("size")??"16";this.#o.querySelector("svg")?.remove();let a=Tt[e];if(a){let s=Zo(a,t);s&&this.#o.appendChild(s);return}let o=ht[e];o&&this.#o.appendChild(Go(o,t))}};customElements.get(h.tagName)||customElements.define(h.tagName,h);var zt=`:host {
  display: block;
  --jo-icon-size: 1rem;
}

.toast {
  display: flex;
  align-items: center;
  gap: var(--spacing-2);
  min-width: 16rem;
  max-width: 28rem;
  padding: var(--spacing-2) var(--spacing-3);
  border-radius: var(--radius-lg);
  border: 1px solid var(--jo-border);
  background: var(--jo-bg);
  color: var(--jo-fg);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  box-shadow: var(--shadow-lg);
  animation: enter 150ms var(--ease-out);
}

.toast[data-variant='success'] {
  background: var(--jo-success);
  color: var(--color-white);
  border-color: var(--jo-success-border);
}

.toast[data-variant='warning'] {
  background: var(--jo-warning);
  color: var(--color-white);
  border-color: var(--jo-warning-border);
}

.toast[data-variant='error'] {
  background: var(--jo-destructive);
  color: var(--color-white);
  border-color: var(--jo-destructive-border);
}

.toast[data-variant='info'] {
  background: var(--jo-bg);
  color: var(--jo-fg);
  border-color: var(--jo-border);
}

.message {
  flex: 1;
  min-width: 0;
  word-wrap: break-word;
}

.close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 1.25rem;
  height: 1.25rem;
  padding: 0;
  margin: 0;
  background: transparent;
  color: inherit;
  border: 0;
  border-radius: var(--radius-sm);
  cursor: pointer;
  opacity: 0.7;
  --jo-icon-size: 0.875rem;
}

.close:hover {
  opacity: 1;
}

.close:focus-visible {
  outline: 2px solid currentColor;
  outline-offset: 2px;
  opacity: 1;
}

@keyframes enter {
  from {
    opacity: 0;
    transform: translateY(-8px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@media (prefers-reduced-motion: reduce) {
  .toast {
    animation: enter-fade 150ms var(--ease-out);
  }

  @keyframes enter-fade {
    from {
      opacity: 0;
    }
    to {
      opacity: 1;
    }
  }
}
`;var Pt=new CSSStyleSheet;Pt.replaceSync(zt);var Ko={success:"check-circle",warning:"alert-triangle",error:"x-circle",info:"info"},x=class extends HTMLElement{static tagName="jo-toast";static observedAttributes=["variant","message"];#o;#e;#a;#t;#r;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),Pt],this.#e=document.createElement("div"),this.#e.className="toast",this.#e.setAttribute("aria-hidden","true"),this.#a=document.createElement("jo-icon"),this.#a.setAttribute("data-role","variant-icon"),this.#t=document.createElement("span"),this.#t.className="message",this.#r=document.createElement("button"),this.#r.type="button",this.#r.className="close",this.#r.setAttribute("aria-label","Dismiss notification");let e=document.createElement("jo-icon");e.setAttribute("name","x"),this.#r.appendChild(e),this.#r.addEventListener("click",()=>this.#i()),this.#o.addEventListener("keydown",t=>{t.key==="Escape"&&this.#i()}),this.#e.append(this.#a,this.#t,this.#r),this.#o.appendChild(this.#e)}connectedCallback(){this.#s()}attributeChangedCallback(){this.#s()}#s(){let e=this.getAttribute("variant")??"info";this.#e.dataset.variant=e,this.#a.setAttribute("name",Ko[e]??"info"),this.#t.textContent=this.getAttribute("message")??""}#i(){this.dispatchEvent(new CustomEvent("jo-toast-dismiss",{bubbles:!0,composed:!0}))}};customElements.get(x.tagName)||customElements.define(x.tagName,x);var Nt=new CSSStyleSheet;Nt.replaceSync(mt);var Ht=3,Dt=1e3,p=class extends HTMLElement{static tagName="jo-toast-host";#o;#e;#a;#t;#r=[];#s=[];#i=!1;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),Nt],this.#e=document.createElement("div"),this.#e.className="stack",this.#e.setAttribute("data-position","top-center"),this.#a=document.createElement("div"),this.#a.className="live",this.#a.setAttribute("role","status"),this.#a.setAttribute("aria-live","polite"),this.#a.setAttribute("aria-atomic","true"),this.#t=document.createElement("div"),this.#t.className="live",this.#t.setAttribute("role","alert"),this.#t.setAttribute("aria-live","assertive"),this.#t.setAttribute("aria-atomic","true"),this.#o.append(this.#e,this.#a,this.#t),this.#e.addEventListener("pointerenter",()=>this.#u()),this.#e.addEventListener("pointerleave",()=>this.#p()),this.#e.addEventListener("focusin",()=>this.#u()),this.#e.addEventListener("focusout",()=>this.#p()),this.#e.addEventListener("jo-toast-dismiss",e=>{let t=e.target,a=this.#r.find(o=>o.el===t);a&&this.dismiss(a.id)})}setPosition(e){this.#e.setAttribute("data-position",e)}enqueue(e){let t=Date.now(),a=this.#r.find(o=>o.variant===e.variant&&o.message===e.message&&t-o.registeredAt<=Dt);return a?(a.duration!=="sticky"&&(this.#f(a),a.startedAt=t,a.registeredAt=t,a.remaining=a.duration,this.#i||this.#d(a)),{id:a.id,deduped:!0}):this.#r.length>=Ht?(this.#s.push(e),this.#c(e),{id:e.id,deduped:!1}):(this.#l(e),this.#c(e),{id:e.id,deduped:!1})}dismiss(e){let t=this.#r.findIndex(o=>o.id===e);if(t===-1){let o=this.#s.findIndex(s=>s.id===e);o!==-1&&this.#s.splice(o,1);return}let a=this.#r[t];a&&(this.#f(a),a.el.remove(),this.#r.splice(t,1),this.#n())}#l(e){let t=document.createElement("jo-toast");t.setAttribute("variant",e.variant),t.setAttribute("message",e.message),this.#e.appendChild(t);let a=Date.now(),o={id:e.id,el:t,variant:e.variant,message:e.message,duration:e.duration,timerId:null,startedAt:a,registeredAt:a,remaining:e.duration==="sticky"?0:e.duration};this.#r.push(o),e.duration!=="sticky"&&!this.#i&&this.#d(o)}#n(){if(this.#r.length>=Ht)return;let e=this.#s.shift();e&&this.#l(e)}#d(e){e.duration!=="sticky"&&(e.startedAt=Date.now(),e.timerId=window.setTimeout(()=>{this.dismiss(e.id)},e.remaining))}#f(e){e.timerId!==null&&(window.clearTimeout(e.timerId),e.timerId=null)}#u(){if(this.#i)return;this.#i=!0;let e=Date.now();for(let t of this.#r){if(t.duration==="sticky"||t.timerId===null)continue;let a=e-t.startedAt;t.remaining=Math.max(0,t.remaining-a),this.#f(t)}}#p(){if(this.#i){this.#i=!1;for(let e of this.#r)e.duration!=="sticky"&&this.#d(e)}}#c(e){let t=e.variant==="error"?this.#t:this.#a,a=document.createElement("div");a.textContent=e.message,t.appendChild(a),window.setTimeout(()=>{a.remove()},Dt)}};customElements.get(p.tagName)||customElements.define(p.tagName,p);var _o={success:4e3,info:4e3,warning:6e3,error:"sticky"},lt="top-center",Rt=0;function Qo(){let r=document.body.querySelector(p.tagName);return r||(r=document.createElement(p.tagName),document.body.appendChild(r)),r.setPosition(lt),r}function $o(){return Rt+=1,`jo-toast-${Rt}`}var nt={show(r){let e=r.variant??"info",t=r.duration??_o[e];return Qo().enqueue({id:$o(),variant:e,message:r.message,duration:t}).id},dismiss(r){document.body.querySelector(p.tagName)?.dismiss(r)},configure(r){r.position&&(lt=r.position,document.body.querySelector(p.tagName)?.setPosition(lt))}};var Ft=`:host {
  display: inline-flex;
  --jo-icon-size: 1rem;
}

:host([size='xs']),
:host([size='icon-xs']) {
  --jo-icon-size: 0.75rem;
}

:host([size='sm']),
:host([size='icon-sm']) {
  --jo-icon-size: 0.875rem;
}

:host([size='lg']),
:host([size='icon-lg']) {
  --jo-icon-size: 1.125rem;
}

button {
  font: inherit;
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  padding-inline: var(--jo-button-padding-x);
  height: var(--spacing-7);
  border-start-start-radius: var(--button-radius-start, var(--button-radius));
  border-end-start-radius: var(--button-radius-start, var(--button-radius));
  border-start-end-radius: var(--button-radius-end, var(--button-radius));
  border-end-end-radius: var(--button-radius-end, var(--button-radius));
  border: var(--border-width) solid transparent;
  cursor: pointer;
  transition: var(--transition-all);
  white-space: nowrap;
  user-select: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--spacing);

  &:active {
    transform: translateY(1px);
  }

  &:focus-visible {
    outline: var(--jo-focus-ring-width) solid var(--jo-focus-ring-color);
    outline-offset: var(--jo-focus-ring-offset);
  }
}

.icon-slot {
  display: contents;
}

button[data-size='xs'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  padding-inline: var(--jo-button-padding-x-xs);
  height: var(--spacing-5);
}

button[data-size='sm'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  padding-inline: var(--jo-button-padding-x-sm);
  height: var(--spacing-6);
}

button[data-size='lg'] {
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
  padding-inline: var(--jo-button-padding-x-lg);
  height: var(--spacing-8);
}

button[data-size='icon-xs'],
button[data-size='icon-sm'],
button[data-size='icon'],
button[data-size='icon-lg'] {
  padding-inline: 0;
  gap: 0;
  aspect-ratio: 1;
}

button[data-size='icon-xs'] {
  height: var(--spacing-5);
  width: var(--spacing-5);
}

button[data-size='icon-sm'] {
  height: var(--spacing-6);
  width: var(--spacing-6);
}

button[data-size='icon'] {
  height: var(--spacing-7);
  width: var(--spacing-7);
}

button[data-size='icon-lg'] {
  height: var(--spacing-8);
  width: var(--spacing-8);
}

button[data-variant='primary'] {
  background: var(--jo-button-primary-bg);
  color: var(--jo-button-primary-fg);
  border-color: var(--jo-button-primary-border);

  &:hover {
    background: var(--jo-button-primary-bg-hover);
  }
}

button[data-variant='secondary'] {
  background: var(--jo-button-secondary-bg);
  color: var(--jo-button-secondary-fg);
  border-color: var(--jo-button-secondary-border);

  &:hover {
    background: var(--jo-button-secondary-bg-hover);
  }
}

button[data-variant='success'] {
  background: var(--jo-button-success-bg);
  color: var(--jo-button-success-fg);
  border-color: var(--jo-button-success-border);

  &:hover {
    background: var(--jo-button-success-bg-hover);
  }
}

button[data-variant='destructive'] {
  background: var(--jo-button-destructive-bg);
  color: var(--jo-button-destructive-fg);
  border-color: var(--jo-button-destructive-border);

  &:hover {
    background: var(--jo-button-destructive-bg-hover);
  }
}

button[data-variant='ghost'] {
  background: var(--jo-button-ghost-bg);
  color: var(--jo-button-ghost-fg);
  border-color: var(--jo-button-ghost-border);

  &:hover {
    background: var(--jo-button-ghost-bg-hover);
  }
}

button[data-variant='link'] {
  background: var(--jo-button-link-bg);
  color: var(--jo-button-link-fg);
  border-color: var(--jo-button-link-border);
  text-decoration: underline;
  text-underline-offset: 3px;
  padding-inline: 0;

  &:hover {
    color: var(--jo-button-link-fg-hover);
    background: var(--jo-button-link-bg-hover);
  }
}

button[data-variant='outline'] {
  background: var(--jo-button-outline-bg);
  color: var(--jo-button-outline-fg);
  border-color: var(--jo-button-outline-border);

  &:hover {
    background: var(--jo-button-outline-bg-hover);
  }
}

button[disabled] {
  opacity: var(--jo-disabled-opacity);
  pointer-events: none;
}
`;var Bt=new CSSStyleSheet;Bt.replaceSync(Ft);var g=class extends HTMLElement{static tagName="jo-button";static observedAttributes=["variant","disabled","size"];#o;#e;#a;#t;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),Bt],this.#e=document.createElement("button"),this.#a=this.#r("icon-left"),this.#t=this.#r("icon-right"),this.#e.appendChild(this.#a),this.#e.appendChild(document.createElement("slot")),this.#e.appendChild(this.#t),this.#o.appendChild(this.#e)}connectedCallback(){this.#s()}attributeChangedCallback(){this.#s()}#r(e){let t=document.createElement("span");t.className="icon-slot",t.hidden=!0;let a=document.createElement("slot");return a.name=e,a.addEventListener("slotchange",()=>{t.hidden=a.assignedElements().length===0}),t.appendChild(a),t}#s(){this.#e.dataset.variant=this.getAttribute("variant")??"primary",this.#e.dataset.size=this.getAttribute("size")??"default",this.#e.disabled=this.hasAttribute("disabled")}};customElements.get(g.tagName)||customElements.define(g.tagName,g);var Ot=`jo-button-group {
  display: inline-flex;
  flex-wrap: nowrap;
  align-items: center;
  gap: var(--jo-button-group-gap);
  --jo-icon-size: 1rem;
}

jo-button-group[size='xs'] {
  --jo-icon-size: 0.75rem;
}

jo-button-group[size='sm'] {
  --jo-icon-size: 0.875rem;
}

jo-button-group[size='lg'] {
  --jo-icon-size: 1.125rem;
}

jo-button-group[attached] {
  gap: 0;
}

/* Attached: collapse touching corners on adjacent children and overlap borders
   so the seam is a single stroke, not a doubled one. */
jo-button-group[attached] > *:not(:first-child) {
  --button-radius-start: 0;
  margin-inline-start: calc(var(--border-width) * -1);
}

jo-button-group[attached] > *:not(:last-child) {
  --button-radius-end: 0;
}

/* Hovered/focused child should sit on top so its border is visible above the
   collapsed seam. */
jo-button-group[attached] > *:hover,
jo-button-group[attached] > *:focus-within {
  position: relative;
  z-index: 1;
}

jo-button-group[disabled] {
  opacity: var(--jo-disabled-opacity);
  pointer-events: none;
}
`;var qt=new CSSStyleSheet;qt.replaceSync(Ot);var b=class extends HTMLElement{static tagName="jo-button-group";connectedCallback(){l(qt),this.hasAttribute("role")||this.setAttribute("role","group")}};customElements.get(b.tagName)||customElements.define(b.tagName,b);var It=`:host {
  display: inline-block;
  vertical-align: middle;
  font: inherit;
  font-family: var(--jo-font);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  color: var(--jo-fg);
  --jo-icon-size: calc(var(--jo-control-size) * 0.7);
}

.wrap {
  display: inline-flex;
  align-items: center;
  gap: var(--jo-control-label-gap);
  cursor: pointer;
}

:host([disabled]) .wrap {
  cursor: not-allowed;
  opacity: var(--jo-disabled-opacity);
}

/* Native input is visually hidden but kept in the layout to drive form
   participation, focus, and a11y semantics. */
input[type='checkbox'] {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  margin: 0;
  opacity: 0;
  cursor: inherit;
}

.box {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--jo-control-size);
  height: var(--jo-control-size);
  flex-shrink: 0;
  border: var(--border-width) solid var(--jo-control-border);
  border-radius: var(--jo-control-radius);
  background: var(--jo-control-bg);
  color: var(--jo-control-checked-fg);
  transition: var(--transition-all);
  outline: var(--jo-focus-ring-width) solid transparent;
  outline-offset: var(--jo-focus-ring-offset);
  box-sizing: border-box;
}

:host(:hover:not([disabled])) .box {
  background: var(--jo-control-bg-hover);
  border-color: var(--jo-control-border-hover);
}

:host(:focus-within) .box {
  outline-color: var(--jo-focus-ring-color);
}

:host([checked]) .box,
:host([checked]:hover) .box,
:host([indeterminate]) .box,
:host([indeterminate]:hover) .box {
  background: var(--jo-control-checked-bg);
  border-color: var(--jo-control-checked-border);
}

/* Default: glyph hidden until checked or indeterminate. */
.glyph {
  opacity: 0;
  transition: var(--transition-opacity);
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
}

:host([checked]:not([indeterminate])) .glyph[data-glyph='check'],
:host([indeterminate]) .glyph[data-glyph='dash'] {
  opacity: 1;
}

:host([invalid]) .box {
  border-color: var(--jo-control-border-invalid);
}

:host([invalid]:focus-within) .box {
  outline-color: var(--jo-control-focus-ring-color-invalid);
}

/* \u2500\u2500\u2500 Sizes \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

:host([size='xs']) {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  --jo-icon-size: calc(var(--jo-control-size-xs) * 0.7);
}
:host([size='xs']) .box {
  width: var(--jo-control-size-xs);
  height: var(--jo-control-size-xs);
}

:host([size='sm']) {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  --jo-icon-size: calc(var(--jo-control-size-sm) * 0.7);
}
:host([size='sm']) .box {
  width: var(--jo-control-size-sm);
  height: var(--jo-control-size-sm);
}

:host([size='lg']) {
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
  --jo-icon-size: calc(var(--jo-control-size-lg) * 0.7);
}
:host([size='lg']) .box {
  width: var(--jo-control-size-lg);
  height: var(--jo-control-size-lg);
}

/* Empty label slot collapses gap. */
:host(:not(:has(slot:not([name])))) {
  /* fallback when :has is unsupported, no-op */
}

.label {
  user-select: none;
}
.label:empty {
  display: none;
}
`;var Jt=new CSSStyleSheet;Jt.replaceSync(It);var Vt=["name","value","aria-label","aria-labelledby","aria-describedby"],Ut=["disabled","required"],v=class extends HTMLElement{static tagName="jo-checkbox";static formAssociated=!0;static observedAttributes=["checked","indeterminate","invalid","size",...Vt,...Ut];#o;#e;#a;constructor(){super(),this.#o=this.attachShadow({mode:"open",delegatesFocus:!0}),this.#o.adoptedStyleSheets=[i(),Jt];let e=document.createElement("label");e.className="wrap",e.setAttribute("part","wrap");let t=document.createElement("span");t.className="box",t.setAttribute("part","box"),t.setAttribute("aria-hidden","true"),this.#e=document.createElement("input"),this.#e.type="checkbox",this.#e.setAttribute("part","input"),t.appendChild(this.#e);let a=document.createElement("span");a.className="glyph",a.dataset.glyph="check";let o=document.createElement("jo-icon");o.setAttribute("name","check"),a.appendChild(o);let s=document.createElement("span");s.className="glyph",s.dataset.glyph="dash";let n=document.createElement("jo-icon");n.setAttribute("name","minus"),s.appendChild(n),t.append(a,s);let f=document.createElement("span");f.className="label",f.appendChild(document.createElement("slot")),e.append(t,f),this.#o.append(e),this.#a=typeof this.attachInternals=="function"?this.attachInternals():null,this.#e.addEventListener("change",d=>{d.stopPropagation();let u=this.#e.checked,be=this.hasAttribute("indeterminate");this.toggleAttribute("checked",u),this.removeAttribute("indeterminate"),this.#r(),this.dispatchEvent(new CustomEvent("change",{bubbles:!0,composed:!0,detail:{checked:u,value:this.value,previouslyIndeterminate:be}}))})}get checked(){return this.hasAttribute("checked")}set checked(e){this.toggleAttribute("checked",e)}get indeterminate(){return this.hasAttribute("indeterminate")}set indeterminate(e){this.toggleAttribute("indeterminate",e)}get value(){return this.getAttribute("value")??"on"}set value(e){this.setAttribute("value",e)}connectedCallback(){this.hasAttribute("role")||this.setAttribute("role","checkbox"),this.#t()}attributeChangedCallback(){this.#t()}#t(){let e=this.hasAttribute("checked"),t=this.hasAttribute("indeterminate");this.#e.checked=e,this.#e.indeterminate=t;for(let a of Vt){let o=this.getAttribute(a);o===null?this.#e.removeAttribute(a):this.#e.setAttribute(a,o)}for(let a of Ut)this.hasAttribute(a)?this.#e.setAttribute(a,""):this.#e.removeAttribute(a);this.setAttribute("aria-checked",t?"mixed":e?"true":"false"),this.hasAttribute("disabled")?this.setAttribute("aria-disabled","true"):this.removeAttribute("aria-disabled"),this.hasAttribute("invalid")?this.setAttribute("aria-invalid","true"):this.removeAttribute("aria-invalid"),this.#r()}#r(){if(!this.#a)return;let e=this.hasAttribute("checked");this.#a.setFormValue(e?this.value:null)}focus(e){this.#e.focus(e)}blur(){this.#e.blur()}};customElements.get(v.tagName)||customElements.define(v.tagName,v);var Wt=`:host {
  display: block;
}

.trigger-area {
  display: block;
  border-radius: var(--jo-collapsible-radius);
}

::slotted([slot='trigger']) {
  cursor: pointer;
}

:host([disabled]) ::slotted([slot='trigger']) {
  cursor: default;
  opacity: var(--jo-disabled-opacity);
}

.content {
  display: grid;
  grid-template-rows: 0fr;
  transition: grid-template-rows var(--jo-collapsible-transition-duration) ease;
}

:host([open]) .content {
  grid-template-rows: 1fr;
}

.content-inner {
  overflow: hidden;
}

.content-pad {
  padding: var(--jo-collapsible-content-padding-y) var(--jo-collapsible-content-padding-x);
}

@media (prefers-reduced-motion: reduce) {
  .content {
    transition-duration: 0s;
  }
}
`;var Gt=new CSSStyleSheet;Gt.replaceSync(Wt);var or=0;function rr(r){let e=r.tagName.toLowerCase();return e==="button"||e==="jo-button"||e==="a"||e==="input"||e==="select"}var w=class extends HTMLElement{static tagName="jo-collapsible";static observedAttributes=["open","disabled"];#o;#e;#a;#t=null;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),Gt];let e=document.createElement("div");e.className="trigger-area",e.setAttribute("part","trigger-area"),this.#e=document.createElement("slot"),this.#e.name="trigger",e.appendChild(this.#e);let t=document.createElement("div");t.className="content",t.setAttribute("part","content"),this.#a=document.createElement("div"),this.#a.className="content-inner",this.#a.id=`jo-collapsible-panel-${++or}`,this.#a.setAttribute("role","region");let a=document.createElement("div");a.className="content-pad",a.appendChild(document.createElement("slot")),this.#a.appendChild(a),t.appendChild(this.#a),this.#o.append(e,t),this.#e.addEventListener("slotchange",()=>this.#r())}connectedCallback(){this.#r(),this.#l()}disconnectedCallback(){this.#t?.removeEventListener("click",this.#s),this.#t?.removeEventListener("keydown",this.#i)}attributeChangedCallback(e,t,a){t!==a&&(this.#l(),e==="open"&&this.isConnected&&this.#n())}get open(){return this.hasAttribute("open")}set open(e){this.toggleAttribute("open",e)}#r(){let e=this.#e.assignedElements({flatten:!0})[0]??this.querySelector('[slot="trigger"]');this.#t!==e&&(this.#t?.removeEventListener("click",this.#s),this.#t?.removeEventListener("keydown",this.#i),this.#t=e instanceof HTMLElement?e:null,this.#t?.addEventListener("click",this.#s),this.#t?.addEventListener("keydown",this.#i),this.#l())}#s=e=>{this.hasAttribute("disabled")||(e.stopPropagation(),this.open=!this.open)};#i=e=>{e.key!=="Enter"&&e.key!==" "||this.hasAttribute("disabled")||(e.preventDefault(),e.stopPropagation(),this.open=!this.open)};#l(){this.#t&&(this.#t.setAttribute("aria-expanded",String(this.open)),this.#t.setAttribute("aria-controls",this.#a.id),this.#t.toggleAttribute("data-collapsible-open",this.open),this.#t.toggleAttribute("data-collapsible-disabled",this.hasAttribute("disabled")),this.hasAttribute("disabled")?this.#t.setAttribute("aria-disabled","true"):this.#t.removeAttribute("aria-disabled"),rr(this.#t)||(this.#t.setAttribute("role","button"),this.#t.hasAttribute("tabindex")||(this.#t.tabIndex=0)))}#n(){this.dispatchEvent(new CustomEvent("toggle",{bubbles:!0,composed:!0,detail:{open:this.open}}))}};customElements.get(w.tagName)||customElements.define(w.tagName,w);var Zt=`:host {
  display: block;
  color: var(--jo-collapsible-trigger-fg);
}

.row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--jo-collapsible-trigger-gap);
  padding: var(--jo-collapsible-trigger-padding-y) var(--jo-collapsible-trigger-padding-x);
  border-radius: var(--jo-collapsible-radius);
  background: var(--jo-collapsible-trigger-bg);
  transition: var(--transition-background);
}

:host(:hover) .row {
  background: var(--jo-collapsible-trigger-bg-hover);
}

:host([data-collapsible-disabled]) .row {
  background: var(--jo-collapsible-trigger-bg);
}

.text {
  display: grid;
  gap: calc(var(--spacing) * 0.5);
  min-width: 0;
}

.heading {
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  font-weight: var(--font-weight-medium);
}

.description {
  color: var(--jo-collapsible-trigger-fg-description);
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
}

.chevron {
  color: var(--jo-collapsible-chevron-color);
  display: inline-flex;
  flex: none;
  transition: transform var(--jo-collapsible-transition-duration) ease;
}

:host([data-collapsible-open]) .chevron {
  transform: rotate(180deg);
}

@media (prefers-reduced-motion: reduce) {
  .chevron {
    transition-duration: 0s;
  }
}
`;var Xt=new CSSStyleSheet;Xt.replaceSync(Zt);var S=class extends HTMLElement{static tagName="jo-collapsible-trigger";static observedAttributes=["heading","description"];#o;#e;#a;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),Xt];let e=document.createElement("span");e.className="row",e.setAttribute("part","row");let t=document.createElement("span");t.className="text",this.#e=document.createElement("span"),this.#e.className="heading",this.#e.setAttribute("part","heading"),this.#a=document.createElement("span"),this.#a.className="description",this.#a.setAttribute("part","description");let a=document.createElement("span");a.className="chevron",a.setAttribute("part","chevron"),a.setAttribute("aria-hidden","true");let o=document.createElement("jo-icon");o.setAttribute("name","chevron-down"),a.appendChild(o),t.append(this.#e,this.#a),e.append(t,a),this.#o.appendChild(e)}connectedCallback(){this.#t()}attributeChangedCallback(){this.#t()}#t(){this.#e.textContent=this.getAttribute("heading")??"";let e=this.getAttribute("description")??"";this.#a.textContent=e,this.#a.hidden=e===""}};customElements.get(S.tagName)||customElements.define(S.tagName,S);var Kt=`:host {
  display: block;
  color: var(--jo-dropdown-item-fg);
}

:host([variant='destructive']) {
  color: var(--jo-dropdown-item-fg-destructive);
}

.row {
  display: flex;
  align-items: center;
  gap: var(--jo-dropdown-item-gap);
  padding: var(--jo-dropdown-item-padding-y) var(--jo-dropdown-item-padding-x);
  border-radius: var(--jo-dropdown-item-radius);
  cursor: pointer;
  user-select: none;
  outline: none;
}

.row:hover,
.row:focus-visible,
:host([data-active]) .row {
  background: var(--jo-dropdown-item-bg-hover);
}

:host([variant='destructive']) .row:hover,
:host([variant='destructive']) .row:focus-visible,
:host([variant='destructive'][data-active]) .row {
  background: var(--jo-dropdown-item-bg-hover-destructive);
}

:host([disabled]) {
  color: var(--jo-dropdown-item-fg-disabled);
}

:host([disabled]) .row {
  cursor: default;
  pointer-events: none;
}

.leading,
.trailing,
.check {
  display: inline-flex;
  align-items: center;
  flex: none;
}

.label {
  min-width: 0;
  flex: 1;
}

.check {
  width: var(--spacing-3);
  visibility: hidden;
}

:host([checked]) .check {
  visibility: visible;
}

:host(:not([type='checkbox']):not([type='radio'])) .check {
  display: none;
}
`;var _t=new CSSStyleSheet;_t.replaceSync(Kt);var C=class extends HTMLElement{static tagName="jo-dropdown-item";static observedAttributes=["disabled","variant","type","checked"];#o;#e;constructor(){super(),this.#o=this.attachShadow({mode:"open",delegatesFocus:!0}),this.#o.adoptedStyleSheets=[i(),_t],this.#e=document.createElement("div"),this.#e.className="row",this.#e.setAttribute("part","row");let e=document.createElement("span");e.className="check",e.setAttribute("part","check"),e.setAttribute("aria-hidden","true");let t=document.createElement("jo-icon");t.setAttribute("name","check"),e.appendChild(t);let a=document.createElement("span");a.className="leading",a.setAttribute("part","leading");let o=document.createElement("slot");o.name="leading",a.appendChild(o),this.#r(o,a);let s=document.createElement("span");s.className="label",s.setAttribute("part","label"),s.appendChild(document.createElement("slot"));let n=document.createElement("span");n.className="trailing",n.setAttribute("part","trailing");let f=document.createElement("slot");f.name="trailing",n.appendChild(f),this.#r(f,n),this.#e.append(e,a,s,n),this.#o.appendChild(this.#e),this.addEventListener("click",this.#a),this.addEventListener("keydown",this.#t)}connectedCallback(){this.#i()}attributeChangedCallback(){this.#i()}get value(){return this.getAttribute("value")??""}get type(){let e=this.getAttribute("type");return e==="checkbox"||e==="radio"?e:"default"}get checked(){return this.hasAttribute("checked")}set checked(e){this.toggleAttribute("checked",e)}get keepOpen(){return this.hasAttribute("keep-open")||this.type==="checkbox"||this.type==="radio"}select(){if(this.hasAttribute("disabled"))return;let e=this.type;e==="checkbox"&&(this.checked=!this.checked),e==="radio"&&this.#s();let t=e==="default"?{type:e,value:this.value}:{type:e,value:this.value,checked:this.checked};this.dispatchEvent(new CustomEvent("select",{bubbles:!0,composed:!0,detail:t}))}focus(e){this.#e.focus(e)}#a=e=>{e.stopPropagation(),this.select()};#t=e=>{e.key!=="Enter"&&e.key!==" "||(e.preventDefault(),e.stopPropagation(),this.select())};#r(e,t){let a=()=>{t.toggleAttribute("hidden",e.assignedNodes({flatten:!0}).length===0)};e.addEventListener("slotchange",a),a()}#s(){if(this.checked)return;(this.closest("jo-dropdown-group")??this.parentElement)?.querySelectorAll('jo-dropdown-item[type="radio"]').forEach(t=>{t.checked=t===this})}#i(){let e=this.type==="checkbox"?"menuitemcheckbox":this.type==="radio"?"menuitemradio":"menuitem";this.setAttribute("role",e),this.setAttribute("tabindex",this.getAttribute("tabindex")??"-1"),this.toggleAttribute("data-active",this.tabIndex===0),this.hasAttribute("variant")||this.setAttribute("variant","default"),this.hasAttribute("disabled")?this.setAttribute("aria-disabled","true"):this.removeAttribute("aria-disabled"),this.type!=="default"?this.setAttribute("aria-checked",String(this.checked)):this.removeAttribute("aria-checked")}};customElements.get(C.tagName)||customElements.define(C.tagName,C);var lr={bottom:"top",top:"bottom",left:"right",right:"left"};function Qt(r,e,t){return Math.min(Math.max(r,e),t)}function $t(r,e){let{trigger:t,menu:a,align:o,offset:s}=r;if(e==="bottom"||e==="top"){let d=e==="bottom"?t.top+t.height+s:t.top-a.height-s,u=t.left;return o==="center"&&(u=t.left+t.width/2-a.width/2),o==="end"&&(u=t.left+t.width-a.width),{top:d,left:u}}let n=e==="right"?t.left+t.width+s:t.left-a.width-s,f=t.top;return o==="center"&&(f=t.top+t.height/2-a.height/2),o==="end"&&(f=t.top+t.height-a.height),{top:f,left:n}}function Yt(r,e,t){let{menu:a,viewport:o}=r;return t==="bottom"?e.top+a.height>o.height:t==="top"?e.top<0:t==="right"?e.left+a.width>o.width:e.left<0}function xe(r){let e=r.placement,t=$t(r,e);if(Yt(r,t,e)){let a=lr[e],o=$t(r,a);Yt(r,o,a)||(e=a,t=o)}return{top:Math.round(Qt(t.top,0,Math.max(0,r.viewport.height-r.menu.height))),left:Math.round(Qt(t.left,0,Math.max(0,r.viewport.width-r.menu.width))),placement:e}}var ea=`:host {
  display: block;
}

.parent-row {
  display: flex;
  align-items: center;
  min-height: var(--spacing-7);
  gap: var(--jo-dropdown-item-gap);
  padding: var(--jo-dropdown-item-padding-y) var(--jo-dropdown-item-padding-x);
  border-radius: var(--jo-dropdown-item-radius);
  color: var(--jo-dropdown-item-fg);
  cursor: pointer;
  user-select: none;
  outline: none;
}

.parent-row:hover,
.parent-row:focus-visible {
  background: var(--jo-dropdown-item-bg-hover);
}

:host([disabled]) .parent-row {
  color: var(--jo-dropdown-item-fg-disabled);
  cursor: default;
  pointer-events: none;
}

.label {
  flex: 1;
}

.chevron {
  display: inline-flex;
  flex: none;
  opacity: 0.5;
  transition: opacity var(--jo-dropdown-transition-duration) ease;
}

.parent-row:hover .chevron,
.parent-row:focus-visible .chevron {
  opacity: 1;
}

.submenu {
  position: fixed;
  min-width: var(--jo-dropdown-min-width);
  padding: var(--jo-dropdown-padding);
  border: var(--border-width) solid var(--jo-dropdown-border-color);
  border-radius: var(--jo-dropdown-radius);
  background: var(--jo-dropdown-bg);
  box-shadow: var(--jo-dropdown-shadow);
  z-index: var(--jo-dropdown-submenu-z);
}

.submenu:not([data-open]) {
  display: none;
}
`;var ta=new CSSStyleSheet;ta.replaceSync(ea);var dr=0,y=class extends HTMLElement{static tagName="jo-dropdown-submenu";static observedAttributes=["label","disabled","open"];#o;#e;#a;#t;#r=null;#s=null;#i=!1;constructor(){super(),this.#o=this.attachShadow({mode:"open",delegatesFocus:!0}),this.#o.adoptedStyleSheets=[i(),ta],this.#e=document.createElement("div"),this.#e.className="parent-row",this.#e.setAttribute("part","parent-row"),this.#e.setAttribute("role","menuitem"),this.#e.tabIndex=-1,this.#a=document.createElement("span"),this.#a.className="label";let e=document.createElement("span");e.className="chevron",e.setAttribute("aria-hidden","true");let t=document.createElement("jo-icon");t.setAttribute("name","chevron-right"),e.appendChild(t),this.#e.append(this.#a,e),this.#t=document.createElement("div"),this.#t.className="submenu",this.#t.setAttribute("part","submenu"),this.#t.setAttribute("role","menu"),this.#t.setAttribute("popover","manual"),this.#t.id=`jo-dropdown-submenu-${++dr}`,this.#t.appendChild(document.createElement("slot")),this.#o.append(this.#e,this.#t),this.#e.addEventListener("click",this.#u),this.#e.addEventListener("keydown",this.#p),this.#e.addEventListener("pointerenter",this.#x),this.#e.addEventListener("pointerleave",this.#m),this.#t.addEventListener("pointerenter",this.#g),this.#t.addEventListener("pointerleave",this.#m),this.addEventListener("keydown",this.#c)}connectedCallback(){this.#l()}disconnectedCallback(){this.#r!==null&&window.clearTimeout(this.#r),this.#s!==null&&window.clearTimeout(this.#s)}attributeChangedCallback(){this.#l()}get open(){return this.hasAttribute("open")}set open(e){this.toggleAttribute("open",e)}focus(e){this.#e.focus(e)}#l(){this.#a.textContent=this.getAttribute("label")??"",this.#e.setAttribute("aria-haspopup","menu"),this.#e.setAttribute("aria-controls",this.#t.id),this.#e.setAttribute("aria-expanded",String(this.open)),this.hasAttribute("disabled")?this.#e.setAttribute("aria-disabled","true"):this.#e.removeAttribute("aria-disabled"),this.#t.toggleAttribute("data-open",this.open),this.#n(),this.open&&this.#d()}#n(){this.open&&!this.#i?(typeof this.#t.showPopover=="function"&&this.#t.showPopover(),this.#i=!0):!this.open&&this.#i&&(typeof this.#t.hidePopover=="function"&&this.#t.hidePopover(),this.#i=!1)}#d(){let e=this.#e.getBoundingClientRect(),t=this.#t.getBoundingClientRect(),a=xe({trigger:{top:e.top,left:e.left,width:e.width,height:e.height},menu:{width:t.width||192,height:t.height||0},viewport:{width:window.innerWidth||1024,height:window.innerHeight||768},placement:"right",align:"start",offset:4});this.#t.style.top=`${a.top}px`,this.#t.style.left=`${a.left}px`}#f(){this.hasAttribute("disabled")||(this.open=!this.open)}#u=e=>{e.stopPropagation(),this.#f()};#p=e=>{e.key!=="ArrowRight"&&e.key!=="Enter"||(e.preventDefault(),e.stopPropagation(),this.open=!0,this.querySelector("jo-dropdown-item:not([disabled])")?.focus())};#c=e=>{e.key!=="ArrowLeft"&&e.key!=="Escape"||(e.preventDefault(),e.stopPropagation(),this.open=!1,this.#e.focus())};#x=()=>{this.#s!==null&&window.clearTimeout(this.#s),this.#s=null,this.#r=window.setTimeout(()=>{this.open=!0,this.#r=null},120)};#m=()=>{this.#r!==null&&window.clearTimeout(this.#r),this.#r=null,this.#s=window.setTimeout(()=>{this.open=!1,this.#s=null},250)};#g=()=>{this.#s!==null&&window.clearTimeout(this.#s),this.#s=null}};customElements.get(y.tagName)||customElements.define(y.tagName,y);var aa=`:host {
  display: inline-block;
}

.menu {
  position: fixed;
  inset: auto;
  min-width: var(--jo-dropdown-min-width);
  padding: var(--jo-dropdown-padding);
  border: var(--border-width) solid var(--jo-dropdown-border-color);
  border-radius: var(--jo-dropdown-radius);
  background: var(--jo-dropdown-bg);
  color: var(--jo-dropdown-item-fg);
  box-shadow: var(--jo-dropdown-shadow);
  z-index: var(--jo-dropdown-z);
}

.menu:not([data-open]) {
  display: none;
}
`;var oa=new CSSStyleSheet;oa.replaceSync(aa);var ur=0,k=class extends HTMLElement{static tagName="jo-dropdown";static observedAttributes=["open","placement","align","offset","disabled"];#o;#e;#a;#t=null;#r=null;#s="";#i=null;#l=!1;#n=new WeakSet;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),oa],this.#e=document.createElement("slot"),this.#e.name="trigger",this.#a=document.createElement("div"),this.#a.className="menu",this.#a.setAttribute("part","menu"),this.#a.setAttribute("role","menu"),this.#a.setAttribute("popover","manual"),this.#a.id=`jo-dropdown-menu-${++ur}`,this.#a.appendChild(document.createElement("slot")),this.#o.append(this.#e,this.#a),this.#e.addEventListener("slotchange",()=>this.#d()),this.#e.addEventListener("click",this.#h),this.#e.addEventListener("keydown",this.#b),this.addEventListener("keydown",this.#C),this.addEventListener("select",this.#y)}connectedCallback(){this.#d(),this.#p()}disconnectedCallback(){this.#S(),this.#i!==null&&window.clearTimeout(this.#i)}attributeChangedCallback(e,t,a){t!==a&&(this.#p(),e==="open"&&this.isConnected&&(this.dispatchEvent(new CustomEvent(this.open?"open":"close",{bubbles:!0,composed:!0})),this.open?this.#g():this.#t?.focus()))}get open(){return this.hasAttribute("open")}set open(e){this.toggleAttribute("open",e)}get placement(){let e=this.getAttribute("placement");return e==="top"||e==="left"||e==="right"?e:"bottom"}get align(){let e=this.getAttribute("align");return e==="center"||e==="end"?e:"start"}get offset(){let e=Number(this.getAttribute("offset"));return Number.isFinite(e)?e:4}#d(){let e=this.#e.assignedElements({flatten:!0})[0]??this.querySelector('[slot="trigger"]');this.#t!==e&&(this.#t?.removeEventListener("click",this.#h),this.#t?.removeEventListener("keydown",this.#b),this.#r?.removeEventListener("click",this.#h),this.#r?.removeEventListener("keydown",this.#b),this.#t=e instanceof HTMLElement?e:null,this.#r=this.#t?.shadowRoot??null,this.#t?.addEventListener("click",this.#h),this.#t?.addEventListener("keydown",this.#b),this.#r?.addEventListener("click",this.#h),this.#r?.addEventListener("keydown",this.#b),this.#p())}#f(){return Array.from(this.querySelectorAll("jo-dropdown-item")).filter(e=>!e.closest("jo-dropdown-submenu"))}#u(){return this.#f().filter(e=>!e.hasAttribute("disabled"))}#p(){this.#t?.setAttribute("aria-haspopup","menu"),this.#t?.setAttribute("aria-controls",this.#a.id),this.#t?.setAttribute("aria-expanded",String(this.open)),this.hasAttribute("disabled")?this.#t?.setAttribute("aria-disabled","true"):this.#t?.removeAttribute("aria-disabled"),this.#a.toggleAttribute("data-open",this.open),this.#c(),this.#x(),this.open?(this.#m(),this.#k()):this.#S()}#c(){this.open&&!this.#l?(typeof this.#a.showPopover=="function"&&this.#a.showPopover(),this.#l=!0):!this.open&&this.#l&&(typeof this.#a.hidePopover=="function"&&this.#a.hidePopover(),this.#l=!1)}#x(){let e=this.#u(),t=e.find(a=>a.tabIndex===0)??e.find(a=>a.checked)??e[0];for(let a of this.#f())a.tabIndex=a===t?0:-1,a.toggleAttribute("data-active",a===t)}#m(){if(!this.#t)return;let e=this.#t.getBoundingClientRect(),t=this.#a.getBoundingClientRect(),a=xe({trigger:{top:e.top,left:e.left,width:e.width,height:e.height},menu:{width:t.width||192,height:t.height||0},viewport:{width:window.innerWidth||1024,height:window.innerHeight||768},placement:this.placement,align:this.align,offset:this.offset});this.#a.style.top=`${a.top}px`,this.#a.style.left=`${a.left}px`,this.#a.dataset.placement=a.placement}#g(){let e=this.#u(),t=e.find(a=>a.type==="radio"&&a.checked)??e[0];if(t){for(let a of this.#f())a.tabIndex=a===t?0:-1,a.toggleAttribute("data-active",a===t);t.focus()}}#h=e=>{this.#n.has(e)||(this.#n.add(e),e.stopPropagation(),!this.hasAttribute("disabled")&&(this.open=!this.open))};#b=e=>{this.#n.has(e)||(this.#n.add(e),!(e.key!=="ArrowDown"&&e.key!=="Enter"&&e.key!==" ")&&(this.hasAttribute("disabled")||(e.preventDefault(),e.stopPropagation(),this.open=!0)))};#C=e=>{if(!this.open)return;let t=this.#u();if(t.length===0)return;let a=t.findIndex(s=>s.tabIndex===0),o=s=>{let n=t[(s+t.length)%t.length];for(let f of this.#f())f.tabIndex=f===n?0:-1,f.toggleAttribute("data-active",f===n);n.focus()};if(e.key==="Escape"||e.key==="Tab"){e.preventDefault(),this.open=!1;return}if(e.key==="ArrowDown"){e.preventDefault(),o(a+1);return}if(e.key==="ArrowUp"){e.preventDefault(),o(a-1);return}if(e.key==="Home"){e.preventDefault(),o(0);return}if(e.key==="End"){e.preventDefault(),o(t.length-1);return}if(/^[a-z0-9]$/i.test(e.key)){this.#i!==null&&window.clearTimeout(this.#i),this.#s+=e.key.toLowerCase(),this.#i=window.setTimeout(()=>{this.#s="",this.#i=null},500);let s=t.findIndex(n=>n.textContent?.trim().toLowerCase().startsWith(this.#s));s>=0&&o(s)}};#y=e=>{let t=e.target;!(t instanceof HTMLElement)||t.tagName.toLowerCase()!=="jo-dropdown-item"||(e.stopImmediatePropagation(),this.dispatchEvent(new CustomEvent("select",{bubbles:!0,composed:!0,detail:e.detail})),t.keepOpen||(this.open=!1))};#w=e=>{let t=e.target;t instanceof Node&&(this.contains(t)||this.#o.contains(t)||(this.open=!1))};#v=()=>this.#m();#k(){document.addEventListener("pointerdown",this.#w),document.addEventListener("scroll",this.#v,!0),window.addEventListener("resize",this.#v)}#S(){document.removeEventListener("pointerdown",this.#w),document.removeEventListener("scroll",this.#v,!0),window.removeEventListener("resize",this.#v)}};customElements.get(k.tagName)||customElements.define(k.tagName,k);var ra=`:host {
  display: block;
}

.label {
  padding: var(--jo-dropdown-group-label-padding-y) var(--jo-dropdown-group-label-padding-x);
  color: var(--jo-dropdown-group-label-fg);
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  font-weight: var(--font-weight-medium);
}

.items {
  display: block;
}
`;var sa=new CSSStyleSheet;sa.replaceSync(ra);var j=class extends HTMLElement{static tagName="jo-dropdown-group";static observedAttributes=["label"];#o;#e;#a;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),sa],this.#e=document.createElement("div"),this.#e.className="label",this.#e.setAttribute("part","label"),this.#a=document.createElement("div"),this.#a.className="items",this.#a.setAttribute("part","items"),this.#a.appendChild(document.createElement("slot")),this.#o.append(this.#e,this.#a)}connectedCallback(){this.#t()}attributeChangedCallback(){this.#t()}#t(){let e=this.getAttribute("label")??"";this.#e.textContent=e,this.#e.hidden=e==="",this.setAttribute("role","group"),e?this.setAttribute("aria-label",e):this.removeAttribute("aria-label")}};customElements.get(j.tagName)||customElements.define(j.tagName,j);var ia=`:host {
  display: block;
  padding: var(--jo-dropdown-group-label-padding-y) var(--jo-dropdown-group-label-padding-x);
  color: var(--jo-dropdown-group-label-fg);
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  font-weight: var(--font-weight-medium);
}
`;var la=new CSSStyleSheet;la.replaceSync(ia);var A=class extends HTMLElement{static tagName="jo-dropdown-label";constructor(){super();let e=this.attachShadow({mode:"open"});e.adoptedStyleSheets=[i(),la];let t=document.createElement("slot");e.appendChild(t)}};customElements.get(A.tagName)||customElements.define(A.tagName,A);var na=`:host {
  display: block;
}

.line {
  height: var(--border-width);
  margin: var(--jo-dropdown-separator-margin-y) calc(var(--jo-dropdown-padding) * -1);
  background: var(--jo-dropdown-separator-color);
}
`;var da=new CSSStyleSheet;da.replaceSync(na);var E=class extends HTMLElement{static tagName="jo-dropdown-separator";constructor(){super();let e=this.attachShadow({mode:"open"});e.adoptedStyleSheets=[i(),da];let t=document.createElement("div");t.className="line",t.setAttribute("part","line"),e.appendChild(t)}connectedCallback(){this.setAttribute("role","separator")}};customElements.get(E.tagName)||customElements.define(E.tagName,E);var fa=`:host {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: inherit;
  line-height: 0;
}

.spinner {
  display: inline-block;
  width: var(--jo-spinner-size);
  height: var(--jo-spinner-size);
  border: var(--jo-spinner-stroke-width) solid
    oklch(from var(--jo-spinner-border-color) l c h / 0.3);
  border-block-start-color: var(--jo-spinner-border-color);
  border-radius: var(--radius-full);
  animation: var(--jo-spinner-animation);
  flex-shrink: 0;
}

.spinner[data-size='xs'] {
  width: var(--jo-spinner-size-xs);
  height: var(--jo-spinner-size-xs);
  border-width: var(--jo-spinner-stroke-width-xs);
}

.spinner[data-size='sm'] {
  width: var(--jo-spinner-size-sm);
  height: var(--jo-spinner-size-sm);
  border-width: var(--jo-spinner-stroke-width-sm);
}

.spinner[data-size='lg'] {
  width: var(--jo-spinner-size-lg);
  height: var(--jo-spinner-size-lg);
  border-width: var(--jo-spinner-stroke-width-lg);
}

.spinner[data-variant='inverse'] {
  --jo-spinner-border-color: var(--jo-spinner-inverse-border-color);
}

@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .spinner {
    animation: none;
  }
}
`;var ua=new CSSStyleSheet;ua.replaceSync(fa);var M=class extends HTMLElement{static tagName="jo-spinner";static observedAttributes=["size","variant"];#o;#e;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),ua],this.#e=document.createElement("span"),this.#e.className="spinner",this.#e.setAttribute("aria-hidden","true"),this.#o.appendChild(this.#e)}connectedCallback(){this.#a()}attributeChangedCallback(){this.#a()}#a(){this.#e.dataset.size=this.getAttribute("size")??"default",this.#e.dataset.variant=this.getAttribute("variant")??"default"}};customElements.get(M.tagName)||customElements.define(M.tagName,M);var pa=`:host {
  display: inline-flex;
  align-items: center;
}

.badge {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing);
  padding-inline: var(--jo-badge-padding-x);
  padding-block: var(--jo-badge-padding-y);
  border-radius: var(--badge-radius, var(--radius-full));
  border: var(--border-width) solid transparent;
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  font-weight: var(--font-weight-medium);
  white-space: nowrap;
  user-select: none;
  --jo-icon-size: var(--jo-badge-icon-size);
  --jo-spinner-border-color: currentColor;
}

/* \u2500\u2500\u2500 Variants \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

.badge[data-variant='default'] {
  background: var(--jo-badge-default-bg);
  color: var(--jo-badge-default-fg);
  border-color: var(--jo-badge-default-border);
}

.badge[data-variant='secondary'] {
  background: var(--jo-badge-secondary-bg);
  color: var(--jo-badge-secondary-fg);
  border-color: var(--jo-badge-secondary-border);
}

.badge[data-variant='success'] {
  background: var(--jo-badge-success-bg);
  color: var(--jo-badge-success-fg);
  border-color: var(--jo-badge-success-border);
}

.badge[data-variant='destructive'] {
  background: var(--jo-badge-destructive-bg);
  color: var(--jo-badge-destructive-fg);
  border-color: var(--jo-badge-destructive-border);
}

.badge[data-variant='warning'] {
  background: var(--jo-badge-warning-bg);
  color: var(--jo-badge-warning-fg);
  border-color: var(--jo-badge-warning-border);
}

.badge[data-variant='outline'] {
  background: var(--jo-badge-outline-bg);
  color: var(--jo-badge-outline-fg);
  border-color: var(--jo-badge-outline-border);
}

.badge jo-spinner {
  --jo-spinner-size: var(--jo-badge-spinner-size);
  --jo-spinner-stroke-width: var(--jo-badge-spinner-stroke-width);
  --jo-spinner-animation: var(--jo-badge-spinner-animation);
}

.indicator {
  width: var(--jo-badge-indicator-size);
  height: var(--jo-badge-indicator-size);
  border-radius: var(--radius-full);
  background: currentColor;
  flex-shrink: 0;
}
`;var ca=new CSSStyleSheet;ca.replaceSync(pa);var L=class extends HTMLElement{static tagName="jo-badge";static observedAttributes=["variant","loading","indicator"];#o;#e;#a=null;#t=null;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),ca],this.#e=document.createElement("span"),this.#e.className="badge",this.#e.appendChild(document.createElement("slot")),this.#o.appendChild(this.#e)}connectedCallback(){this.#r()}attributeChangedCallback(){this.#r()}#r(){this.#e.dataset.variant=this.getAttribute("variant")??"default";let e=this.hasAttribute("loading"),t=this.hasAttribute("indicator");e&&!this.#a?(this.#a=document.createElement("jo-spinner"),this.#e.prepend(this.#a)):!e&&this.#a&&(this.#a.remove(),this.#a=null),t&&!e?this.#t||(this.#t=document.createElement("span"),this.#t.className="indicator",this.#t.setAttribute("aria-hidden","true"),this.#e.prepend(this.#t)):this.#t&&(this.#t.remove(),this.#t=null)}};customElements.get(L.tagName)||customElements.define(L.tagName,L);var ma=`:host {
  display: block;
}

.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--jo-empty-state-gap);
  min-block-size: var(--jo-empty-state-block-min-height);
  padding-block: var(--jo-empty-state-block-padding-y);
  padding-inline: var(--jo-empty-state-block-padding-x);
  text-align: center;
  color: var(--jo-empty-state-fg);
}

.empty-state[data-variant='page'] {
  min-block-size: var(--jo-empty-state-page-min-height);
  padding-block: var(--jo-empty-state-page-padding-y);
  padding-inline: var(--jo-empty-state-page-padding-x);
  gap: var(--jo-empty-state-page-gap);
}

.visual {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  inline-size: var(--jo-empty-state-visual-size);
  block-size: var(--jo-empty-state-visual-size);
  border-radius: var(--jo-empty-state-visual-radius);
  background: var(--jo-empty-state-visual-bg);
  color: var(--jo-empty-state-visual-fg);
  --jo-icon-size: var(--jo-empty-state-icon-size);
}

.empty-state[data-variant='page'] .visual {
  inline-size: var(--jo-empty-state-page-visual-size);
  block-size: var(--jo-empty-state-page-visual-size);
  --jo-icon-size: var(--jo-empty-state-page-icon-size);
}

.content {
  display: grid;
  gap: var(--jo-empty-state-content-gap);
  max-inline-size: var(--jo-empty-state-content-max-width);
}

.title {
  color: var(--jo-empty-state-title-fg);
  font-size: var(--jo-empty-state-title-font-size);
  line-height: var(--jo-empty-state-title-line-height);
  font-weight: var(--jo-empty-state-title-font-weight);
}

.empty-state[data-variant='page'] .title {
  font-size: var(--jo-empty-state-page-title-font-size);
  line-height: var(--jo-empty-state-page-title-line-height);
}

.description {
  color: var(--jo-empty-state-description-fg);
  font-size: var(--jo-empty-state-description-font-size);
  line-height: var(--jo-empty-state-description-line-height);
}

.actions {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-wrap: wrap;
  gap: var(--jo-empty-state-actions-gap);
  margin-block-start: var(--jo-empty-state-actions-margin-top);
}
`;var ha=new CSSStyleSheet;ha.replaceSync(ma);var T=class extends HTMLElement{static tagName="jo-empty-state";static observedAttributes=["variant","icon","loading"];#o;#e;#a;#t;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),ha],this.#e=document.createElement("section"),this.#e.className="empty-state",this.#a=document.createElement("div"),this.#a.className="visual";let e=document.createElement("div");e.className="content";let t=document.createElement("div");t.className="title";let a=document.createElement("slot");a.name="title",t.appendChild(a);let o=document.createElement("div");o.className="description";let s=document.createElement("slot");s.name="description",o.appendChild(s),this.#t=document.createElement("div"),this.#t.className="actions";let n=document.createElement("slot");n.name="actions",this.#t.appendChild(n),e.append(t,o),this.#e.append(this.#a,e,this.#t),this.#o.appendChild(this.#e)}connectedCallback(){this.#r()}attributeChangedCallback(){this.#r()}#r(){let e=this.getAttribute("variant")??"block",t=this.hasAttribute("loading"),a=this.getAttribute("icon");if(this.#e.dataset.variant=e,t?this.setAttribute("aria-busy","true"):this.removeAttribute("aria-busy"),this.#a.replaceChildren(),t){let o=document.createElement("jo-spinner");o.setAttribute("size",e==="page"?"default":"sm"),this.#a.appendChild(o)}else if(a){let o=document.createElement("jo-icon");o.setAttribute("name",a),o.setAttribute("aria-hidden","true"),this.#a.appendChild(o)}this.#a.hidden=this.#a.childElementCount===0,this.#t.hidden=t}};customElements.get(T.tagName)||customElements.define(T.tagName,T);var xa=`jo-card {
  display: flex;
  flex-direction: column;
  gap: var(--jo-card-gap);
  padding-block: var(--jo-card-padding-y);
  padding-inline: var(--jo-card-padding-x);
  background: var(--jo-card-bg);
  color: var(--jo-card-fg);
  border: var(--border-width) solid var(--jo-card-border);
  border-radius: var(--card-radius);
  box-shadow: var(--jo-card-shadow);
}

jo-card[variant='outline'] {
  --jo-card-bg: transparent;
  --jo-card-shadow: none;
}

jo-card[variant='ghost'] {
  --jo-card-bg: transparent;
  --jo-card-border: transparent;
  --jo-card-shadow: none;
}
`;var ga=new CSSStyleSheet;ga.replaceSync(xa);var z=class extends HTMLElement{static tagName="jo-card";connectedCallback(){l(ga)}};customElements.get(z.tagName)||customElements.define(z.tagName,z);var ba=`jo-card-header {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  column-gap: var(--spacing-3);
  row-gap: var(--jo-card-header-gap);
  align-items: start;
}

jo-card-header > * {
  grid-column: 1;
}

jo-card-header > jo-card-action {
  grid-column: 2;
  grid-row: 1 / -1;
  justify-self: end;
  align-self: start;
}

jo-card-header:not(:has(jo-card-action)) {
  grid-template-columns: minmax(0, 1fr);
}
`;var va=new CSSStyleSheet;va.replaceSync(ba);var P=class extends HTMLElement{static tagName="jo-card-header";connectedCallback(){l(va)}};customElements.get(P.tagName)||customElements.define(P.tagName,P);var wa=`jo-card-title {
  display: block;
  font-size: var(--jo-card-title-font-size);
  line-height: var(--text-lg--line-height);
  font-weight: var(--jo-card-title-font-weight);
  color: var(--jo-card-fg);
}
`;var Sa=new CSSStyleSheet;Sa.replaceSync(wa);var H=class extends HTMLElement{static tagName="jo-card-title";connectedCallback(){l(Sa),this.hasAttribute("role")||this.setAttribute("role","heading"),this.hasAttribute("aria-level")||this.setAttribute("aria-level","3")}};customElements.get(H.tagName)||customElements.define(H.tagName,H);var Ca=`jo-card-description {
  display: block;
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  color: var(--jo-card-description-fg);
}
`;var ya=new CSSStyleSheet;ya.replaceSync(Ca);var D=class extends HTMLElement{static tagName="jo-card-description";connectedCallback(){l(ya)}};customElements.get(D.tagName)||customElements.define(D.tagName,D);var ka=`jo-card-action {
  display: inline-flex;
  align-items: center;
  gap: var(--spacing-1);
}
`;var ja=new CSSStyleSheet;ja.replaceSync(ka);var N=class extends HTMLElement{static tagName="jo-card-action";connectedCallback(){l(ja)}};customElements.get(N.tagName)||customElements.define(N.tagName,N);var Aa=`jo-card-content {
  display: block;
}
`;var Ea=new CSSStyleSheet;Ea.replaceSync(Aa);var R=class extends HTMLElement{static tagName="jo-card-content";connectedCallback(){l(Ea)}};customElements.get(R.tagName)||customElements.define(R.tagName,R);var Ma=`jo-card-footer {
  display: flex;
  align-items: center;
  gap: var(--spacing-2);
  background: var(--jo-card-footer-bg);
  padding: var(--jo-card-padding-y) var(--jo-card-padding-x);
  margin-inline: calc(var(--jo-card-padding-x) * -1);
  margin-block-start: auto;
  margin-block-end: calc(var(--jo-card-padding-y) * -1);
  border-bottom-left-radius: var(--card-radius);
  border-bottom-right-radius: var(--card-radius);
}
`;var La=new CSSStyleSheet;La.replaceSync(Ma);var F=class extends HTMLElement{static tagName="jo-card-footer";connectedCallback(){l(La)}};customElements.get(F.tagName)||customElements.define(F.tagName,F);var Ta=`jo-alert {
  position: relative;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  column-gap: var(--jo-alert-gap);
  row-gap: var(--jo-alert-row-gap);
  align-items: start;
  padding-block: var(--jo-alert-padding-y);
  padding-inline: var(--jo-alert-padding-x);
  border: var(--border-width) solid var(--jo-alert-border);
  border-radius: var(--alert-radius);
  background: var(--jo-alert-bg);
  color: var(--jo-alert-fg);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  --jo-icon-size: 1rem;
}

jo-alert[dismissible] {
  padding-inline-end: calc(var(--jo-alert-padding-x) + var(--spacing-5));
}

jo-alert:not(:has(> jo-icon)) {
  grid-template-columns: minmax(0, 1fr);
}

jo-alert > jo-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  grid-column: 1;
  grid-row: 1 / -1;
  align-self: center;
  color: var(--jo-alert-fg);
}

jo-alert > jo-alert-title,
jo-alert > jo-alert-description,
jo-alert > :not(jo-icon) {
  grid-column: 2;
}

jo-alert:not(:has(> jo-icon)) > jo-alert-title,
jo-alert:not(:has(> jo-icon)) > jo-alert-description,
jo-alert:not(:has(> jo-icon)) > :not(jo-icon) {
  grid-column: 1;
}

jo-alert[variant='info'] {
  --jo-alert-bg: var(--jo-alert-info-bg);
  --jo-alert-fg: var(--jo-alert-info-fg);
  --jo-alert-border: var(--jo-alert-info-border);
}

jo-alert[variant='success'] {
  --jo-alert-bg: var(--jo-alert-success-bg);
  --jo-alert-fg: var(--jo-alert-success-fg);
  --jo-alert-border: var(--jo-alert-success-border);
}

jo-alert[variant='warning'] {
  --jo-alert-bg: var(--jo-alert-warning-bg);
  --jo-alert-fg: var(--jo-alert-warning-fg);
  --jo-alert-border: var(--jo-alert-warning-border);
}

jo-alert[variant='destructive'] {
  --jo-alert-bg: var(--jo-alert-destructive-bg);
  --jo-alert-fg: var(--jo-alert-destructive-fg);
  --jo-alert-border: var(--jo-alert-destructive-border);
}

jo-alert-title {
  display: block;
  font-weight: var(--font-weight-medium);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  color: var(--jo-alert-fg);
}

jo-alert-description {
  display: block;
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  color: var(--jo-alert-fg);
  opacity: 0.85;
}

jo-alert-title + jo-alert-description {
  margin-block-start: calc(var(--jo-alert-row-gap) * -1 + var(--spacing));
}

jo-alert > .dismiss {
  position: absolute;
  top: var(--spacing);
  inset-inline-end: var(--spacing);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--spacing-4);
  height: var(--spacing-4);
  padding: 0;
  margin: 0;
  background: transparent;
  color: inherit;
  border: 0;
  border-radius: var(--radius-sm);
  cursor: pointer;
  opacity: 0.6;
  transition: var(--transition-opacity);
  --jo-icon-size: 0.875rem;
}

jo-alert > .dismiss:hover {
  opacity: 1;
  background: oklch(from currentColor l c h / 0.1);
}

jo-alert > .dismiss:focus-visible {
  opacity: 1;
  outline: var(--jo-focus-ring-width) solid currentColor;
  outline-offset: 1px;
}
`;var za=new CSSStyleSheet;za.replaceSync(Ta);var B=class extends HTMLElement{static tagName="jo-alert";static observedAttributes=["dismissible"];#o=null;connectedCallback(){if(l(za),!this.hasAttribute("role")){let e=this.getAttribute("variant");this.setAttribute("role",e==="destructive"||e==="warning"?"alert":"status")}this.#e()}attributeChangedCallback(){this.isConnected&&this.#e()}#e(){let e=this.hasAttribute("dismissible");if(e&&!this.#o){let t=document.createElement("button");t.type="button",t.className="dismiss",t.setAttribute("aria-label","Dismiss");let a=document.createElement("jo-icon");a.setAttribute("name","x"),t.appendChild(a),t.addEventListener("click",()=>this.#a()),this.appendChild(t),this.#o=t}else!e&&this.#o&&(this.#o.remove(),this.#o=null)}#a(){let e=new CustomEvent("dismiss",{bubbles:!0,composed:!0,cancelable:!0});this.dispatchEvent(e)&&this.remove()}};customElements.get(B.tagName)||customElements.define(B.tagName,B);var O=class extends HTMLElement{static tagName="jo-alert-title"};customElements.get(O.tagName)||customElements.define(O.tagName,O);var q=class extends HTMLElement{static tagName="jo-alert-description"};customElements.get(q.tagName)||customElements.define(q.tagName,q);var Pa=`:host {
  display: inline-block;
  vertical-align: middle;
  font: inherit;
  font-family: var(--jo-font);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  color: var(--jo-fg);
}

.wrap {
  display: inline-flex;
  align-items: center;
  gap: var(--jo-control-label-gap);
  cursor: pointer;
}

:host([disabled]) .wrap {
  cursor: not-allowed;
  opacity: var(--jo-disabled-opacity);
}

input[type='checkbox'] {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  margin: 0;
  opacity: 0;
  cursor: inherit;
}

.track {
  position: relative;
  display: inline-flex;
  align-items: center;
  width: var(--jo-switch-track-w);
  height: var(--jo-switch-track-h);
  flex-shrink: 0;
  border: var(--border-width) solid transparent;
  border-radius: var(--switch-radius);
  background: var(--jo-switch-track-bg);
  transition: var(--transition-all);
  outline: var(--jo-focus-ring-width) solid transparent;
  outline-offset: var(--jo-focus-ring-offset);
  box-sizing: border-box;
}

:host(:focus-within) .track {
  outline-color: var(--jo-focus-ring-color);
}

:host([checked]) .track {
  background: var(--jo-switch-track-bg-checked);
}

.thumb {
  position: absolute;
  top: var(--jo-switch-thumb-inset);
  left: var(--jo-switch-thumb-inset);
  width: calc(var(--jo-switch-track-h) - var(--jo-switch-thumb-inset) * 2 - var(--border-width) * 2);
  height: calc(var(--jo-switch-track-h) - var(--jo-switch-thumb-inset) * 2 - var(--border-width) * 2);
  border-radius: var(--switch-radius);
  background: var(--jo-switch-thumb-bg);
  box-shadow: var(--shadow-xs);
  transition: var(--transition-all);
}

:host([checked]) .thumb {
  left: calc(
    var(--jo-switch-track-w) - var(--jo-switch-track-h) + var(--jo-switch-thumb-inset)
  );
}

:host([invalid]) .track {
  outline-color: var(--jo-control-focus-ring-color-invalid);
}

/* \u2500\u2500\u2500 Sizes \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

:host([size='xs']) {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
}
:host([size='xs']) .track {
  width: var(--jo-switch-track-w-xs);
  height: var(--jo-switch-track-h-xs);
}
:host([size='xs']) .thumb {
  width: calc(var(--jo-switch-track-h-xs) - var(--jo-switch-thumb-inset) * 2 - var(--border-width) * 2);
  height: calc(var(--jo-switch-track-h-xs) - var(--jo-switch-thumb-inset) * 2 - var(--border-width) * 2);
}
:host([size='xs'][checked]) .thumb {
  left: calc(var(--jo-switch-track-w-xs) - var(--jo-switch-track-h-xs) + var(--jo-switch-thumb-inset));
}

:host([size='sm']) {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
}
:host([size='sm']) .track {
  width: var(--jo-switch-track-w-sm);
  height: var(--jo-switch-track-h-sm);
}
:host([size='sm']) .thumb {
  width: calc(var(--jo-switch-track-h-sm) - var(--jo-switch-thumb-inset) * 2 - var(--border-width) * 2);
  height: calc(var(--jo-switch-track-h-sm) - var(--jo-switch-thumb-inset) * 2 - var(--border-width) * 2);
}
:host([size='sm'][checked]) .thumb {
  left: calc(var(--jo-switch-track-w-sm) - var(--jo-switch-track-h-sm) + var(--jo-switch-thumb-inset));
}

:host([size='lg']) {
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
}
:host([size='lg']) .track {
  width: var(--jo-switch-track-w-lg);
  height: var(--jo-switch-track-h-lg);
}
:host([size='lg']) .thumb {
  width: calc(var(--jo-switch-track-h-lg) - var(--jo-switch-thumb-inset) * 2 - var(--border-width) * 2);
  height: calc(var(--jo-switch-track-h-lg) - var(--jo-switch-thumb-inset) * 2 - var(--border-width) * 2);
}
:host([size='lg'][checked]) .thumb {
  left: calc(var(--jo-switch-track-w-lg) - var(--jo-switch-track-h-lg) + var(--jo-switch-thumb-inset));
}

.label {
  user-select: none;
}
.label:empty {
  display: none;
}
`;var Na=new CSSStyleSheet;Na.replaceSync(Pa);var Ha=["name","value","aria-label","aria-labelledby","aria-describedby"],Da=["disabled","required"],I=class extends HTMLElement{static tagName="jo-switch";static formAssociated=!0;static observedAttributes=["checked","invalid","size",...Ha,...Da];#o;#e;#a;#t=!1;constructor(){super(),this.#o=this.attachShadow({mode:"open",delegatesFocus:!0}),this.#o.adoptedStyleSheets=[i(),Na];let e=document.createElement("label");e.className="wrap",e.setAttribute("part","wrap");let t=document.createElement("span");t.className="track",t.setAttribute("part","track"),t.setAttribute("aria-hidden","true"),this.#e=document.createElement("input"),this.#e.type="checkbox",this.#e.setAttribute("role","switch"),this.#e.setAttribute("part","input"),t.appendChild(this.#e);let a=document.createElement("span");a.className="thumb",a.setAttribute("part","thumb"),t.appendChild(a);let o=document.createElement("span");o.className="label",o.appendChild(document.createElement("slot")),e.append(t,o),this.#o.append(e),this.#a=typeof this.attachInternals=="function"?this.attachInternals():null,this.#e.addEventListener("change",s=>{s.stopPropagation();let n=this.#e.checked;this.toggleAttribute("checked",n),this.#s(),this.dispatchEvent(new CustomEvent("change",{bubbles:!0,composed:!0,detail:{checked:n,value:this.value}}))})}get checked(){return this.hasAttribute("checked")}set checked(e){this.toggleAttribute("checked",e)}get value(){return this.getAttribute("value")??"on"}set value(e){this.setAttribute("value",e)}connectedCallback(){this.hasAttribute("role")||this.setAttribute("role","switch"),this.#t=this.hasAttribute("checked"),this.#r()}attributeChangedCallback(){this.#r()}#r(){let e=this.hasAttribute("checked");this.#e.checked=e;for(let t of Ha){let a=this.getAttribute(t);a===null?this.#e.removeAttribute(t):this.#e.setAttribute(t,a)}for(let t of Da)this.hasAttribute(t)?this.#e.setAttribute(t,""):this.#e.removeAttribute(t);this.setAttribute("aria-checked",e?"true":"false"),this.hasAttribute("disabled")?this.setAttribute("aria-disabled","true"):this.removeAttribute("aria-disabled"),this.hasAttribute("invalid")?this.setAttribute("aria-invalid","true"):this.removeAttribute("aria-invalid"),this.#s()}#s(){this.#a&&this.#a.setFormValue(this.checked?this.value:null)}formResetCallback(){this.toggleAttribute("checked",this.#t),this.#r()}formStateRestoreCallback(e){this.toggleAttribute("checked",e!==null),this.#r()}focus(e){this.#e.focus(e)}blur(){this.#e.blur()}};customElements.get(I.tagName)||customElements.define(I.tagName,I);var Ra=`:host {
  display: inline-flex;
  vertical-align: middle;
  width: var(--jo-avatar-size);
  height: var(--jo-avatar-size);
  flex-shrink: 0;
  --jo-icon-size: 60%;
}

.root {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
  border-radius: var(--avatar-radius);
  border: var(--border-width) solid var(--jo-avatar-border);
  background: var(--jo-avatar-bg);
  color: var(--jo-avatar-fg);
  font-weight: var(--jo-avatar-font-weight);
  overflow: hidden;
  user-select: none;
  box-sizing: border-box;
}

/* When initials are computed from a name, the host gets data-tinted and the
   bg/fg are derived from the per-letter hue via OKLCH so themes control
   lightness/chroma centrally. */
:host([data-tinted]) .root {
  background: oklch(var(--jo-avatar-letter-l) var(--jo-avatar-letter-c) var(--jo-avatar-letter-hue));
  color: var(--jo-avatar-letter-fg);
}

.image {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: none;
}

:host([data-loaded='true']) .image {
  display: block;
}

.fallback {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 100%;
  font-size: calc(var(--jo-avatar-size) * 0.3);
  line-height: 1;
  text-transform: uppercase;
  letter-spacing: var(--tracking-tight);
}

:host([data-loaded='true']) .fallback {
  display: none;
}

.initials[hidden] {
  display: none;
}

/* Hide the computed initials when consumers have provided slotted content. */
:host([data-has-slotted='true']) .initials {
  display: none;
}

/* \u2500\u2500\u2500 Sizes \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

:host([size='xs']) {
  width: var(--jo-avatar-size-xs);
  height: var(--jo-avatar-size-xs);
}
:host([size='xs']) .fallback {
  font-size: calc(var(--jo-avatar-size-xs) * 0.4);
}

:host([size='sm']) {
  width: var(--jo-avatar-size-sm);
  height: var(--jo-avatar-size-sm);
}
:host([size='sm']) .fallback {
  font-size: calc(var(--jo-avatar-size-sm) * 0.4);
}

:host([size='lg']) {
  width: var(--jo-avatar-size-lg);
  height: var(--jo-avatar-size-lg);
}
:host([size='lg']) .fallback {
  font-size: calc(var(--jo-avatar-size-lg) * 0.4);
}

/* \u2500\u2500\u2500 Shape variants \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

:host([shape='square']) .root {
  border-radius: var(--radius-md);
}
`;var Fa=new CSSStyleSheet;Fa.replaceSync(Ra);function Mr(r){let e=r.trim().split(/\s+/).filter(Boolean);return e.length===0?"":e.length===1?e[0].slice(0,2).toUpperCase():(e[0][0]+e[e.length-1][0]).toUpperCase()}function Lr(r){if(r.length===0)return null;let e=r.charCodeAt(0);return e<65||e>90?null:Math.round((e-65)*360/26)}var V=class extends HTMLElement{static tagName="jo-avatar";static observedAttributes=["src","alt","name","fallback","size","shape"];#o;#e;#a;#t;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),Fa];let e=document.createElement("span");e.className="root",e.setAttribute("part","root"),this.#e=document.createElement("img"),this.#e.className="image",this.#e.setAttribute("part","image"),this.#e.addEventListener("load",()=>{this.dataset.loaded="true"}),this.#e.addEventListener("error",()=>{delete this.dataset.loaded});let t=document.createElement("span");t.className="fallback",t.setAttribute("part","fallback"),this.#a=document.createElement("span"),this.#a.className="initials",this.#a.setAttribute("part","initials"),this.#t=document.createElement("slot"),this.#t.addEventListener("slotchange",()=>this.#s()),t.append(this.#a,this.#t),e.append(this.#e,t),this.#o.appendChild(e)}connectedCallback(){this.hasAttribute("role")||this.setAttribute("role","img"),this.#r(),this.#s()}attributeChangedCallback(){this.#r()}#r(){let e=this.getAttribute("src"),t=this.getAttribute("alt")??this.getAttribute("name")??"";e?(this.#e.getAttribute("src")!==e&&(delete this.dataset.loaded,this.#e.setAttribute("src",e)),this.#e.alt=""):(this.#e.removeAttribute("src"),delete this.dataset.loaded);let a=this.getAttribute("fallback"),o=this.getAttribute("name"),s="";a?s=a:o&&(s=Mr(o)),this.#a.textContent=s;let n=Lr(s.charAt(0).toUpperCase());n!==null?(this.style.setProperty("--jo-avatar-letter-hue",String(n)),this.dataset.tinted=""):(this.style.removeProperty("--jo-avatar-letter-hue"),delete this.dataset.tinted),t?this.setAttribute("aria-label",t):this.removeAttribute("aria-label")}#s(){let e=this.#t.assignedNodes({flatten:!0}).length>0;this.dataset.hasSlotted=e?"true":"false"}};customElements.get(V.tagName)||customElements.define(V.tagName,V);var Ba=`jo-form {
  display: flex;
  flex-direction: column;
  gap: var(--jo-form-gap);
}

jo-form[disabled] {
  opacity: var(--jo-disabled-opacity);
  pointer-events: none;
}
`;var Oa=new CSSStyleSheet;Oa.replaceSync(Ba);var U=class extends HTMLElement{static tagName="jo-form";connectedCallback(){l(Oa)}};customElements.get(U.tagName)||customElements.define(U.tagName,U);var qa=`jo-form-field {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--jo-form-field-gap);
}

jo-form-field[disabled] {
  opacity: var(--jo-disabled-opacity);
}
`;var Ia=new CSSStyleSheet;Ia.replaceSync(qa);var J=class extends HTMLElement{static tagName="jo-form-field";connectedCallback(){l(Ia)}};customElements.get(J.tagName)||customElements.define(J.tagName,J);var Va=`:host {
  display: inline-block;
  width: 100%;
}

input {
  font: inherit;
  font-family: var(--jo-font);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  padding-inline: var(--jo-input-padding-x);
  height: var(--spacing-7);
  width: 100%;
  border-start-start-radius: var(--input-radius-start, var(--input-radius));
  border-end-start-radius: var(--input-radius-start, var(--input-radius));
  border-start-end-radius: var(--input-radius-end, var(--input-radius));
  border-end-end-radius: var(--input-radius-end, var(--input-radius));
  border: var(--border-width) solid var(--jo-input-border);
  background: var(--jo-input-bg);
  color: var(--jo-input-fg);
  transition: var(--transition-all);
  box-sizing: border-box;
  outline: var(--jo-focus-ring-width) solid transparent;
  outline-offset: var(--jo-focus-ring-offset);

  &::placeholder {
    color: var(--jo-input-fg-placeholder);
  }

  &:hover:not([disabled]):not([readonly]) {
    background: var(--jo-input-bg-hover);
  }

  &:focus-visible {
    outline-color: var(--jo-focus-ring-color);
  }

  &[disabled] {
    opacity: var(--jo-disabled-opacity);
    cursor: not-allowed;
  }

  &[readonly] {
    background: var(--jo-input-bg-readonly);
  }
}

/* \u2500\u2500\u2500 Sizes \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

input[data-size='xs'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  padding-inline: var(--jo-input-padding-x-xs);
  height: var(--spacing-5);
}

input[data-size='sm'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  padding-inline: var(--jo-input-padding-x-sm);
  height: var(--spacing-6);
}

input[data-size='lg'] {
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
  padding-inline: var(--jo-input-padding-x-lg);
  height: var(--spacing-8);
}

/* \u2500\u2500\u2500 Invalid \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

:host([invalid]) input,
input[data-invalid='true'] {
  border-color: var(--jo-input-border-invalid);
  color: var(--jo-input-fg-invalid);
}

:host([invalid]) input:focus-visible,
input[data-invalid='true']:focus-visible {
  outline-color: var(--jo-input-focus-ring-color-invalid);
}
`;var Wa=new CSSStyleSheet;Wa.replaceSync(Va);var Hr=new Set(["text","email","password","tel","url","search","number"]),Ua=["name","placeholder","autocomplete","inputmode","pattern","min","max","step","minlength","maxlength","aria-label","aria-labelledby","aria-describedby"],Ja=["disabled","required","readonly"],W=class extends HTMLElement{static tagName="jo-input";static formAssociated=!0;static observedAttributes=["type","size","value","invalid",...Ua,...Ja];#o;#e;#a;#t="";constructor(){super(),this.#o=this.attachShadow({mode:"open",delegatesFocus:!0}),this.#o.adoptedStyleSheets=[i(),Wa],this.#e=document.createElement("input"),this.#e.setAttribute("part","input"),this.#o.appendChild(this.#e),this.#a=typeof this.attachInternals=="function"?this.attachInternals():null,this.#e.addEventListener("input",e=>{e.stopPropagation(),this.#t=this.#e.value,this.#a?.setFormValue(this.#t),this.dispatchEvent(new CustomEvent("input",{bubbles:!0,composed:!0,detail:{value:this.#t}}))}),this.#e.addEventListener("change",e=>{e.stopPropagation(),this.#t=this.#e.value,this.#a?.setFormValue(this.#t),this.dispatchEvent(new CustomEvent("change",{bubbles:!0,composed:!0,detail:{value:this.#t}}))})}get value(){return this.#t}set value(e){this.#t=e,this.#e.value=this.#t,this.#a?.setFormValue(this.#t)}connectedCallback(){let e=this.getAttribute("value");e!==null&&this.#t===""&&(this.#t=e),this.#r()}attributeChangedCallback(e){if(e==="value"){let t=this.getAttribute("value")??"";t!==this.#t&&(this.#t=t)}this.#r()}#r(){let e=this.getAttribute("type")??"text",t=Hr.has(e)?e:"text";this.#e.type=t,this.#e.dataset.size=this.getAttribute("size")??"default";for(let o of Ua){let s=this.getAttribute(o);s===null?this.#e.removeAttribute(o):this.#e.setAttribute(o,s)}for(let o of Ja)this.hasAttribute(o)?this.#e.setAttribute(o,""):this.#e.removeAttribute(o);let a=this.hasAttribute("invalid");this.#e.dataset.invalid=a?"true":"false",a?this.#e.setAttribute("aria-invalid","true"):this.#e.removeAttribute("aria-invalid"),this.#e.value!==this.#t&&(this.#e.value=this.#t),this.#a?.setFormValue(this.#t)}focus(e){this.#e.focus(e)}blur(){this.#e.blur()}};customElements.get(W.tagName)||customElements.define(W.tagName,W);var Ga=`jo-input-addon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 auto;
  white-space: nowrap;
  user-select: none;
  font: inherit;
  font-family: var(--jo-font);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  height: var(--spacing-7);
  padding-inline: var(--jo-input-padding-x);
  background: var(--jo-input-bg-readonly);
  color: var(--jo-input-fg);
  border: var(--border-width) solid var(--jo-input-border);
  box-sizing: border-box;
  border-start-start-radius: var(--input-radius-start, var(--input-radius));
  border-end-start-radius: var(--input-radius-start, var(--input-radius));
  border-start-end-radius: var(--input-radius-end, var(--input-radius));
  border-end-end-radius: var(--input-radius-end, var(--input-radius));
}

jo-input-addon[size='xs'] {
  height: var(--spacing-5);
  padding-inline: var(--jo-input-padding-x-xs);
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
}

jo-input-addon[size='sm'] {
  height: var(--spacing-6);
  padding-inline: var(--jo-input-padding-x-sm);
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
}

jo-input-addon[size='lg'] {
  height: var(--spacing-8);
  padding-inline: var(--jo-input-padding-x-lg);
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
}
`;var Za=new CSSStyleSheet;Za.replaceSync(Ga);var G=class extends HTMLElement{static tagName="jo-input-addon";connectedCallback(){l(Za)}};customElements.get(G.tagName)||customElements.define(G.tagName,G);var Xa=`jo-input-description {
  display: block;
  color: var(--jo-input-description-fg);
  font-family: var(--jo-font);
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
}

jo-input-description > p {
  margin: 0;
  color: inherit;
  font: inherit;
}

jo-input-description:empty,
jo-input-description[hidden] {
  display: none;
}

/* \u2500\u2500\u2500 Sizes \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

jo-input-description[size='lg'] {
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
}
`;var Ka=new CSSStyleSheet;Ka.replaceSync(Xa);var Z=class extends HTMLElement{static tagName="jo-input-description";#o=null;#e=!1;connectedCallback(){l(Ka),this.#e||(this.#a(),this.#e=!0)}#a(){let e=document.createElement("p");for(;this.firstChild;)e.appendChild(this.firstChild);this.appendChild(e),this.#o=e}get message(){return this.#o?.textContent??""}set message(e){this.#o&&(this.#o.textContent=e??"")}};customElements.get(Z.tagName)||customElements.define(Z.tagName,Z);var _a=`jo-input-error-message {
  display: block;
  color: var(--jo-input-error-message-fg);
  font-family: var(--jo-font);
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
}

jo-input-error-message > p {
  margin: 0;
  color: inherit;
  font: inherit;
}

jo-input-error-message[data-empty='true'],
jo-input-error-message[hidden] {
  display: none;
}

/* \u2500\u2500\u2500 Sizes \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

jo-input-error-message[size='lg'] {
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
}
`;var Qa=new CSSStyleSheet;Qa.replaceSync(_a);var X=class extends HTMLElement{static tagName="jo-input-error-message";#o=null;#e=null;#a=!1;connectedCallback(){l(Qa),this.#a||(this.#t(),this.#a=!0),this.#r(),this.#s()}disconnectedCallback(){this.#e?.disconnect(),this.#e=null}#t(){this.hasAttribute("role")||this.setAttribute("role","alert"),this.hasAttribute("aria-live")||this.setAttribute("aria-live","polite");let e=document.createElement("p");for(;this.firstChild;)e.appendChild(this.firstChild);this.appendChild(e),this.#o=e}#r(){!this.#o||this.#e||(this.#e=new MutationObserver(()=>this.#s()),this.#e.observe(this.#o,{characterData:!0,childList:!0,subtree:!0}))}get message(){return this.#o?.textContent??""}set message(e){this.#o&&(this.#o.textContent=e??"",this.#s())}#s(){let t=(this.#o?.textContent??"").trim()==="";this.dataset.empty=t?"true":"false"}};customElements.get(X.tagName)||customElements.define(X.tagName,X);var $a=`jo-input-group {
  display: inline-flex;
  flex-wrap: nowrap;
  align-items: stretch;
  width: 100%;
  --jo-icon-size: 1rem;
  /* Buttons inside an input group adopt the input's radius so the cluster
     reads as a single shape. The per-corner overrides need to be re-declared
     here too \u2014 they were already resolved at :root against --button-radius,
     so we re-resolve them against this element's --button-radius. */
  --button-radius: var(--input-radius);
  --button-radius-start: var(--button-radius);
  --button-radius-end: var(--button-radius);
}

jo-input-group[size='xs'] {
  --jo-icon-size: 0.75rem;
}

jo-input-group[size='sm'] {
  --jo-icon-size: 0.875rem;
}

jo-input-group[size='lg'] {
  --jo-icon-size: 1.125rem;
}

/* Inputs flex-grow; addons (buttons, badges, plain text) keep their natural
   width. */
jo-input-group > jo-input {
  flex: 1 1 auto;
  min-width: 0;
}

/* Selects inside a group must not collapse below their longest option, otherwise
   the chevron can overlap the value text in narrow cells. */
jo-input-group > jo-native-select {
  min-width: max-content;
}

/* Collapse touching corners on adjacent children and overlap borders so
   adjacent edges share a single stroke. */
jo-input-group > *:not(:first-child) {
  --button-radius-start: 0;
  --input-radius-start: 0;
  margin-inline-start: calc(var(--border-width) * -1);
}

jo-input-group > *:not(:last-child) {
  --button-radius-end: 0;
  --input-radius-end: 0;
}

/* Hovered/focused child sits on top so its border is visible above the seam. */
jo-input-group > *:hover,
jo-input-group > *:focus-within {
  position: relative;
  z-index: 1;
}

jo-input-group[disabled] {
  opacity: var(--jo-disabled-opacity);
  pointer-events: none;
}
`;var Ya=new CSSStyleSheet;Ya.replaceSync($a);var K=class extends HTMLElement{static tagName="jo-input-group";connectedCallback(){l(Ya),this.hasAttribute("role")||this.setAttribute("role","group")}};customElements.get(K.tagName)||customElements.define(K.tagName,K);var eo=`jo-label {
  display: inline-flex;
  align-items: center;
  color: var(--jo-label-fg);
  font-family: var(--jo-font);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  font-weight: var(--jo-label-font-weight);
}

jo-label > label {
  display: inline-flex;
  align-items: baseline;
  gap: var(--jo-label-gap);
  cursor: pointer;
  color: inherit;
  font: inherit;
}

/* \u2500\u2500\u2500 Sizes \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

jo-label[size='xs'],
jo-label[size='sm'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
}

jo-label[size='lg'] {
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
}

/* \u2500\u2500\u2500 Required marker \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

jo-label[required] > label::after {
  content: '*';
  color: var(--jo-label-fg-required);
  font-weight: inherit;
}

/* \u2500\u2500\u2500 Disabled \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

jo-label[disabled] {
  opacity: var(--jo-disabled-opacity);
}

jo-label[disabled] > label {
  cursor: not-allowed;
}
`;var to=new CSSStyleSheet;to.replaceSync(eo);var _=class extends HTMLElement{static tagName="jo-label";static observedAttributes=["for","size","required","disabled"];#o=null;#e=!1;connectedCallback(){l(to),this.#e||(this.#a(),this.#e=!0),this.#t()}attributeChangedCallback(){this.#e&&this.#t()}#a(){let e=document.createElement("label");for(;this.firstChild;)e.appendChild(this.firstChild);this.appendChild(e),this.#o=e}#t(){if(!this.#o)return;let e=this.getAttribute("for");e===null?this.#o.removeAttribute("for"):this.#o.htmlFor=e}};customElements.get(_.tagName)||customElements.define(_.tagName,_);var ao=`:host {
  --jo-icon-size: 1rem;
  display: inline-block;
}

:host([size='xs']) {
  --jo-icon-size: 0.75rem;
}
:host([size='sm']) {
  --jo-icon-size: 0.875rem;
}
:host([size='lg']) {
  --jo-icon-size: 1.125rem;
}

.wrap {
  position: relative;
  width: 100%;
}

select {
  font: inherit;
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  padding-inline: var(--jo-input-padding-x);
  padding-inline-end: calc(var(--jo-input-padding-x) + var(--jo-icon-size) + var(--spacing));
  height: var(--spacing-7);
  border-start-start-radius: var(--input-radius-start, var(--input-radius));
  border-end-start-radius: var(--input-radius-start, var(--input-radius));
  border-start-end-radius: var(--input-radius-end, var(--input-radius));
  border-end-end-radius: var(--input-radius-end, var(--input-radius));
  border: var(--border-width) solid var(--jo-input-border);
  background: var(--jo-input-bg);
  color: var(--jo-input-fg);
  appearance: none;
  cursor: pointer;
  transition: var(--transition-all);
  width: 100%;
  outline: var(--jo-focus-ring-width) solid transparent;
  outline-offset: var(--jo-focus-ring-offset);

  &:hover {
    background: var(--jo-input-bg-hover);
  }

  &:focus-visible {
    outline-color: var(--jo-focus-ring-color);
  }

  &[disabled] {
    opacity: var(--jo-disabled-opacity);
    pointer-events: none;
  }
}

select[data-size='xs'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  height: var(--spacing-5);
  padding-inline: var(--jo-input-padding-x-xs);
  padding-inline-end: calc(var(--jo-input-padding-x-xs) + var(--jo-icon-size) + var(--spacing));
}

select[data-size='sm'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  height: var(--spacing-6);
}

select[data-size='lg'] {
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
  height: var(--spacing-8);
  padding-inline: var(--jo-input-padding-x-lg);
  padding-inline-end: calc(var(--jo-input-padding-x-lg) + var(--jo-icon-size) + var(--spacing));
}

.chevron {
  position: absolute;
  inset-inline-end: var(--spacing-1);
  pointer-events: none;
  color: var(--jo-input-fg);
  top: 50%;
  transform: translateY(-50%);
  display: flex;
  align-items: center;
  justify-content: center;
}

:host([data-placeholder]) select {
  color: var(--jo-input-fg-placeholder);
}
`;var oo=new CSSStyleSheet;oo.replaceSync(ao);var Q=class extends HTMLElement{static tagName="jo-native-select";static observedAttributes=["size","disabled","name","placeholder","required"];static formAssociated=!0;#o;#e;#a;#t=[];#r="";#s=!1;constructor(){super(),this.#o=this.attachShadow({mode:"open",delegatesFocus:!0}),this.#o.adoptedStyleSheets=[i(),oo],this.#e=document.createElement("select"),this.#e.setAttribute("part","select"),this.#a=typeof this.attachInternals=="function"?this.attachInternals():null;let e=document.createElement("span");e.className="wrap",e.setAttribute("part","wrap");let t=document.createElement("span");t.className="chevron",t.setAttribute("part","chevron"),t.setAttribute("aria-hidden","true");let a=document.createElement("jo-icon");a.setAttribute("name","chevron-down"),t.appendChild(a),e.appendChild(this.#e),e.appendChild(t),this.#o.appendChild(e),this.#e.addEventListener("change",o=>{o.stopPropagation(),this.#r=this.#e.value,this.#a?.setFormValue(this.#r),this.dispatchEvent(new CustomEvent("change",{bubbles:!0,composed:!0,detail:{value:this.#r}}))})}get options(){return this.#t}set options(e){this.#t=e,this.#s=!0,this.#i()}get value(){return this.#r}set value(e){this.#r=e??"",this.#i()}connectedCallback(){!this.#s&&this.children.length>0&&(this.#t=this.#f(),this.#s=!0,this.replaceChildren()),this.#i()}attributeChangedCallback(){this.#i()}#i(){this.#e.disabled=this.hasAttribute("disabled"),this.#e.required=this.hasAttribute("required"),this.#e.name=this.getAttribute("name")??"",this.#e.dataset.size=this.getAttribute("size")??"default",this.#l(),this.#r!==""||this.hasAttribute("placeholder")?this.#e.value=this.#r:this.#r=this.#e.value,this.#a?.setFormValue(this.#r)}#l(){this.#e.replaceChildren();let e=this.getAttribute("placeholder"),t=e!==null&&this.#r==="";if(t){let a=document.createElement("option");a.value="",a.textContent=e,a.hidden=!0,a.disabled=!0,a.selected=!0,this.#e.appendChild(a)}for(let a of this.#t)"options"in a?this.#e.appendChild(this.#n(a)):this.#e.appendChild(this.#d(a));t?this.setAttribute("data-placeholder",""):this.removeAttribute("data-placeholder")}#n(e){let t=document.createElement("optgroup");t.label=e.label;for(let a of e.options)t.appendChild(this.#d(a));return t}#d(e){let t=document.createElement("option");return t.value=e.value,t.textContent=e.label,e.disabled&&(t.disabled=!0),t}#f(){let e=[];for(let t of Array.from(this.children))if(t instanceof HTMLOptGroupElement){let a={label:t.label,options:Array.from(t.children).filter(o=>o instanceof HTMLOptionElement).map(o=>this.#u(o))};e.push(a)}else t instanceof HTMLOptionElement&&e.push(this.#u(t));return e}#u(e){let t=(e.textContent??"").trim(),a={value:e.getAttribute("value")??t,label:t};return e.hasAttribute("disabled")&&(a.disabled=!0),a}};customElements.get(Q.tagName)||customElements.define(Q.tagName,Q);var ro=`:host {
  --jo-page-shell-sidebar-current-width: var(--jo-page-shell-sidebar-width);

  display: block;
  block-size: 100%;
  min-block-size: 0;
}

.shell {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  block-size: 100%;
  min-block-size: 0;
  overflow: hidden;
  background: var(--jo-page-shell-bg);
  color: var(--jo-page-shell-fg);
}

.body {
  display: grid;
  grid-template-columns:
    minmax(0, 1fr)
    var(--jo-page-shell-resizer-width)
    minmax(var(--jo-page-shell-sidebar-min-width), var(--jo-page-shell-sidebar-current-width));
  min-block-size: 0;
  min-inline-size: 0;
}

.body[data-sidebar-hidden='true'] {
  grid-template-columns: minmax(0, 1fr);
}

[hidden] {
  display: none;
}
`;var so=`jo-page-shell-content {
  position: relative;
  display: block;
  min-block-size: 0;
  min-inline-size: 0;
  overflow: auto;
  background: var(--jo-page-shell-content-bg);
  padding: var(--spacing-4);
}
`;var io=new CSSStyleSheet;io.replaceSync(so);var $=class extends HTMLElement{static tagName="jo-page-shell-content";connectedCallback(){l(io)}};customElements.get($.tagName)||customElements.define($.tagName,$);var lo=`jo-page-shell-nav {
  min-inline-size: 0;
  border-block-end: var(--border-width) solid var(--jo-page-shell-border);
  background: var(--jo-page-shell-nav-bg);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--spacing-3);
  min-block-size: var(--spacing-11);
  padding-inline: var(--spacing-4);
}
`;var no=new CSSStyleSheet;no.replaceSync(lo);var Y=class extends HTMLElement{static tagName="jo-page-shell-nav";connectedCallback(){l(no)}};customElements.get(Y.tagName)||customElements.define(Y.tagName,Y);var fo=`:host {
  display: block;
  min-block-size: 0;
}

.resizer {
  display: block;
  block-size: 100%;
  inline-size: 100%;
  cursor: col-resize;
  background: var(--jo-page-shell-resizer-bg);
  touch-action: none;
  transition: var(--transition-all);
}

.resizer:hover,
.resizer:focus-visible,
:host([resizing]) .resizer {
  background: var(--jo-page-shell-resizer-bg-hover);
  outline: none;
}
`;var po=new CSSStyleSheet;po.replaceSync(fo);var uo=24,ee=class extends HTMLElement{static tagName="jo-page-shell-resizer";#o;#e;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),po],this.#o.innerHTML='<div class="resizer" role="separator" aria-orientation="vertical" aria-label="Resize sidebar" tabindex="0"></div>',this.#e=this.#o.querySelector(".resizer")}connectedCallback(){this.#e.addEventListener("pointerdown",this.#a),this.addEventListener("keydown",this.#i)}disconnectedCallback(){this.#e.removeEventListener("pointerdown",this.#a),this.removeEventListener("keydown",this.#i),document.removeEventListener("pointermove",this.#t),document.removeEventListener("pointerup",this.#r),document.removeEventListener("pointercancel",this.#s)}#a=e=>{e.preventDefault(),this.setAttribute("resizing",""),this.#e.setPointerCapture?.(e.pointerId),this.dispatchEvent(new CustomEvent("resize-drag-start",{bubbles:!0,composed:!0,detail:{clientX:e.clientX,pointerId:e.pointerId}})),document.addEventListener("pointermove",this.#t),document.addEventListener("pointerup",this.#r),document.addEventListener("pointercancel",this.#s)};#t=e=>{this.dispatchEvent(new CustomEvent("resize-move",{bubbles:!0,composed:!0,detail:{clientX:e.clientX}}))};#r=()=>{this.removeAttribute("resizing"),this.dispatchEvent(new CustomEvent("resize-drag-end",{bubbles:!0,composed:!0})),document.removeEventListener("pointermove",this.#t),document.removeEventListener("pointerup",this.#r),document.removeEventListener("pointercancel",this.#s)};#s=()=>{this.#r()};#i=e=>{if(e.key!=="ArrowLeft"&&e.key!=="ArrowRight")return;e.preventDefault();let t=e.key==="ArrowLeft"?uo:-uo;this.dispatchEvent(new CustomEvent("resize-step",{bubbles:!0,composed:!0,detail:{delta:t}}))}};customElements.get(ee.tagName)||customElements.define(ee.tagName,ee);var co=`jo-page-shell-sidebar {
  display: grid;
  min-block-size: 0;
  min-inline-size: 0;
  overflow: auto;
  border-inline-start: var(--border-width) solid var(--jo-page-shell-border);
  background: var(--jo-page-shell-sidebar-bg);
  padding: var(--spacing-4);
  block-size: 100%;
}
`;var mo=new CSSStyleSheet;mo.replaceSync(co);var te=class extends HTMLElement{static tagName="jo-page-shell-sidebar";connectedCallback(){l(mo)}};customElements.get(te.tagName)||customElements.define(te.tagName,te);var go=new CSSStyleSheet;go.replaceSync(ro);var dt=420,ho=320,xo=720,ae=class extends HTMLElement{static tagName="jo-page-shell";static observedAttributes=["sidebar-hidden","sidebar-max","sidebar-min","sidebar-storage-key","sidebar-width"];#o;#e;#a;#t;#r=0;#s=dt;#i=!1;constructor(){super(),this.#o=this.attachShadow({mode:"open"}),this.#o.adoptedStyleSheets=[i(),go],this.#o.innerHTML=`
      <div class="shell">
        <jo-page-shell-nav><slot name="nav"></slot></jo-page-shell-nav>
        <div class="body">
          <jo-page-shell-content>
            <slot></slot>
          </jo-page-shell-content>
          <jo-page-shell-resizer></jo-page-shell-resizer>
          <jo-page-shell-sidebar><slot name="sidebar"></slot></jo-page-shell-sidebar>
        </div>
      </div>
    `,this.#e=this.#o.querySelector(".body"),this.#a=this.#o.querySelector("jo-page-shell-resizer"),this.#t=this.#o.querySelector("jo-page-shell-sidebar")}get sidebarWidth(){return this.#d(this.#n("sidebar-width",dt))}set sidebarWidth(e){this.setAttribute("sidebar-width",String(this.#d(e)))}get sidebarHidden(){return this.hasAttribute("sidebar-hidden")}set sidebarHidden(e){e?this.hideSidebar():this.showSidebar()}connectedCallback(){this.#a.addEventListener("resize-drag-start",this.#x),this.#a.addEventListener("resize-move",this.#m),this.#a.addEventListener("resize-drag-end",this.#g),this.#a.addEventListener("resize-step",this.#h),this.#u(),this.#l()}disconnectedCallback(){this.#a.removeEventListener("resize-drag-start",this.#x),this.#a.removeEventListener("resize-move",this.#m),this.#a.removeEventListener("resize-drag-end",this.#g),this.#a.removeEventListener("resize-step",this.#h)}attributeChangedCallback(){this.#l()}showSidebar(){this.hasAttribute("sidebar-hidden")&&(this.removeAttribute("sidebar-hidden"),this.#c(!1))}hideSidebar(){this.hasAttribute("sidebar-hidden")||(this.setAttribute("sidebar-hidden",""),this.#c(!0))}toggleSidebar(){this.hasAttribute("sidebar-hidden")?this.showSidebar():this.hideSidebar()}#l(){let e=this.#n("sidebar-min",ho),t=Math.max(e,this.#n("sidebar-max",xo)),a=this.#d(this.#n("sidebar-width",dt),e,t),o=this.hasAttribute("sidebar-hidden");this.style.setProperty("--jo-page-shell-sidebar-min-width",`${e}px`),this.style.setProperty("--jo-page-shell-sidebar-max-width",`${t}px`),this.style.setProperty("--jo-page-shell-sidebar-current-width",`${a}px`),this.#e.dataset.sidebarHidden=String(o),this.#a.hidden=o,this.#t.hidden=o}#n(e,t){let a=this.getAttribute(e);if(a===null||a.trim()==="")return t;let o=Number.parseFloat(a);return Number.isFinite(o)?o:t}#d(e,t=this.#n("sidebar-min",ho),a=this.#n("sidebar-max",xo)){let o=Math.max(t,a);return Math.min(Math.max(e,t),o)}#f(e){let t=this.#d(e);this.setAttribute("sidebar-width",String(t)),this.#p(t),this.dispatchEvent(new CustomEvent("sidebar-resize",{bubbles:!0,composed:!0,detail:{width:t}}))}#u(){if(this.#i)return;this.#i=!0;let e=this.getAttribute("sidebar-storage-key");if(!e)return;let t=localStorage.getItem(e);if(t===null)return;let a=Number.parseFloat(t);Number.isFinite(a)&&this.setAttribute("sidebar-width",String(this.#d(a)))}#p(e){let t=this.getAttribute("sidebar-storage-key");t&&localStorage.setItem(t,String(e))}#c(e){this.dispatchEvent(new CustomEvent("sidebar-toggle",{bubbles:!0,composed:!0,detail:{hidden:e}}))}#x=e=>{let{clientX:t}=e.detail;this.setAttribute("resizing",""),this.#r=t,this.#s=this.sidebarWidth};#m=e=>{let{clientX:t}=e.detail,a=this.#r-t;this.#f(this.#s+a)};#g=()=>{this.removeAttribute("resizing")};#h=e=>{let{delta:t}=e.detail;this.#f(this.sidebarWidth+t)}};customElements.get(ae.tagName)||customElements.define(ae.tagName,ae);var bo=`:host {
  display: inline-block;
  vertical-align: middle;
  font: inherit;
  font-family: var(--jo-font);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  color: var(--jo-fg);
  --dot-size: 65%;
  --chip-height: var(--jo-radio-chip-height);
  --chip-padding-x: var(--jo-radio-chip-padding-x);
  --chip-indicator-size: var(--jo-radio-chip-indicator-size);
}

.wrap {
  display: inline-flex;
  align-items: center;
  gap: var(--jo-control-label-gap);
  cursor: pointer;
}

:host([disabled]) .wrap {
  cursor: not-allowed;
  opacity: var(--jo-disabled-opacity);
}

input[type='radio'] {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  margin: 0;
  opacity: 0;
  cursor: inherit;
}

.box {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--jo-control-size);
  height: var(--jo-control-size);
  flex-shrink: 0;
  border: var(--border-width) solid var(--jo-control-border);
  border-radius: var(--radius-full);
  background: var(--jo-control-bg);
  transition: var(--transition-all);
  outline: var(--jo-focus-ring-width) solid transparent;
  outline-offset: var(--jo-focus-ring-offset);
  box-sizing: border-box;
}

.box::before,
.box::after {
  content: none;
}

:host(:hover:not([disabled])) .wrap:not([data-variant='chips']) .box {
  background: var(--jo-control-bg-hover);
  border-color: var(--jo-control-border-hover);
}

:host(:focus-within) .wrap:not([data-variant='chips']) .box {
  outline-color: var(--jo-focus-ring-color);
}

:host([checked]) .wrap:not([data-variant='chips']) .box,
:host([checked]:hover) .wrap:not([data-variant='chips']) .box {
  background: var(--jo-control-checked-bg);
  border-color: var(--jo-control-checked-border);
}

/* Inner dot \u2014 uses checked-fg to read against the filled bg. */
.dot {
  width: var(--dot-size);
  height: var(--dot-size);
  border-radius: var(--radius-full);
  background: var(--jo-control-checked-fg);
  opacity: 0;
  transform: scale(0);
  transition: var(--transition-all);
}

:host([checked]) .dot {
  opacity: 1;
  transform: scale(1);
}

:host([invalid]) .box {
  border-color: var(--jo-control-border-invalid);
}

:host([invalid]:focus-within) .box {
  outline-color: var(--jo-control-focus-ring-color-invalid);
}

/* \u2500\u2500\u2500 Sizes \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

:host([size='xs']) {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  --chip-height: var(--jo-radio-chip-height-xs);
  --chip-padding-x: var(--jo-radio-chip-padding-x-xs);
  --chip-indicator-size: var(--jo-radio-chip-indicator-size-xs);
}
:host([size='xs']) .box {
  width: var(--jo-control-size-xs);
  height: var(--jo-control-size-xs);
}

:host([size='sm']) {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  --chip-height: var(--jo-radio-chip-height-sm);
  --chip-padding-x: var(--jo-radio-chip-padding-x-sm);
  --chip-indicator-size: var(--jo-radio-chip-indicator-size-sm);
}
:host([size='sm']) .box {
  width: var(--jo-control-size-sm);
  height: var(--jo-control-size-sm);
}

:host([size='lg']) {
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
  --chip-height: var(--jo-radio-chip-height-lg);
  --chip-padding-x: var(--jo-radio-chip-padding-x-lg);
  --chip-indicator-size: var(--jo-radio-chip-indicator-size-lg);
}
:host([size='lg']) .box {
  width: var(--jo-control-size-lg);
  height: var(--jo-control-size-lg);
}

.label {
  user-select: none;
}
.label:empty {
  display: none;
}

/* \u2500\u2500\u2500 Chip Variant \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

.wrap[data-variant='chips'] {
  min-height: var(--chip-height);
  padding-inline: var(--chip-padding-x);
  gap: var(--jo-radio-chip-gap);
  border: var(--border-width) solid var(--jo-radio-chip-border);
  border-radius: var(--jo-radio-chip-radius);
  background: var(--jo-radio-chip-bg);
  color: var(--jo-radio-chip-fg);
  transition: var(--transition-all);
  box-sizing: border-box;
}

:host(:hover:not([disabled])) .wrap[data-variant='chips'] {
  background: var(--jo-radio-chip-bg-hover);
}

:host([checked]) .wrap[data-variant='chips'],
:host([checked]:hover) .wrap[data-variant='chips'] {
  background: var(--jo-radio-chip-checked-bg);
  border-color: var(--jo-radio-chip-checked-border);
  color: var(--jo-radio-chip-checked-fg);
}

:host([checked]:hover:not([disabled])) .wrap[data-variant='chips'] {
  background: var(--jo-radio-chip-checked-bg-hover);
}

.wrap[data-variant='chips'] .box {
  width: var(--chip-indicator-size);
  height: var(--chip-indicator-size);
  border: 0;
  background: transparent;
  outline: 0;
}

.wrap[data-variant='chips'] .box::before,
.wrap[data-variant='chips'] .box::after {
  content: '';
  position: absolute;
  inset: 50% auto auto 50%;
  border-radius: var(--radius-full);
  transform: translate(-50%, -50%);
  transition: var(--transition-all);
}

.wrap[data-variant='chips'] .box::before {
  width: var(--chip-indicator-size);
  height: var(--chip-indicator-size);
  background: var(--jo-radio-chip-indicator-bg);
  border: var(--border-width) solid var(--jo-radio-chip-indicator-border);
  box-sizing: border-box;
}

.wrap[data-variant='chips'] .box::after {
  width: calc(var(--chip-indicator-size) * var(--jo-radio-chip-indicator-dot-scale));
  height: calc(var(--chip-indicator-size) * var(--jo-radio-chip-indicator-dot-scale));
  background: var(--jo-radio-chip-indicator-dot-bg);
  opacity: 0;
  transform: translate(-50%, -50%) scale(0);
}

:host([checked]) .wrap[data-variant='chips'] .box::before {
  border-color: var(--jo-radio-chip-indicator-bg);
}

:host([checked]) .wrap[data-variant='chips'] .box::after {
  opacity: 1;
  transform: translate(-50%, -50%) scale(1);
}

.wrap[data-variant='chips'] .dot {
  display: none;
}

:host(:focus-within) .wrap[data-variant='chips'] {
  outline: var(--jo-focus-ring-width) solid var(--jo-focus-ring-color);
  outline-offset: var(--jo-focus-ring-offset);
}

:host(:focus-within) .wrap[data-variant='chips'] .box {
  outline-color: transparent;
}

:host([invalid]) .wrap[data-variant='chips'] {
  border-color: var(--jo-control-border-invalid);
}

:host([invalid]:focus-within) .wrap[data-variant='chips'] {
  outline-color: var(--jo-control-focus-ring-color-invalid);
}
`;var So=new CSSStyleSheet;So.replaceSync(bo);var vo=["name","value","aria-label","aria-labelledby","aria-describedby"],wo=["disabled","required"],oe=class extends HTMLElement{static tagName="jo-radio";static formAssociated=!0;static observedAttributes=["checked","invalid","size","variant",...vo,...wo];#o;#e;#a;#t;constructor(){super(),this.#o=this.attachShadow({mode:"open",delegatesFocus:!0}),this.#o.adoptedStyleSheets=[i(),So],this.#a=document.createElement("label"),this.#a.className="wrap",this.#a.setAttribute("part","wrap");let e=document.createElement("span");e.className="box",e.setAttribute("part","box"),e.setAttribute("aria-hidden","true"),this.#e=document.createElement("input"),this.#e.type="radio",this.#e.setAttribute("part","input"),e.appendChild(this.#e);let t=document.createElement("span");t.className="dot",t.setAttribute("part","dot"),e.appendChild(t);let a=document.createElement("span");a.className="label",a.appendChild(document.createElement("slot")),this.#a.append(e,a),this.#o.append(this.#a),this.#t=typeof this.attachInternals=="function"?this.attachInternals():null,this.#e.addEventListener("change",o=>{o.stopPropagation();let s=this.#e.checked;this.toggleAttribute("checked",s),this.#s(),this.dispatchEvent(new CustomEvent("change",{bubbles:!0,composed:!0,detail:{checked:s,value:this.value}}))})}get checked(){return this.hasAttribute("checked")}set checked(e){this.toggleAttribute("checked",e)}get value(){return this.getAttribute("value")??"on"}set value(e){this.setAttribute("value",e)}connectedCallback(){this.hasAttribute("role")||this.setAttribute("role","radio"),this.#r()}attributeChangedCallback(){this.#r()}#r(){let e=this.hasAttribute("checked");this.#e.checked=e;let t=this.getAttribute("variant");t!==null?this.#a.setAttribute("data-variant",t):this.#a.removeAttribute("data-variant");for(let a of vo){let o=this.getAttribute(a);o===null?this.#e.removeAttribute(a):this.#e.setAttribute(a,o)}for(let a of wo)this.hasAttribute(a)?this.#e.setAttribute(a,""):this.#e.removeAttribute(a);this.setAttribute("aria-checked",e?"true":"false"),this.hasAttribute("disabled")?this.setAttribute("aria-disabled","true"):this.removeAttribute("aria-disabled"),this.hasAttribute("invalid")?this.setAttribute("aria-invalid","true"):this.removeAttribute("aria-invalid"),this.#s()}#s(){this.#t&&this.#t.setFormValue(this.checked?this.value:null)}focus(e){this.#e.focus(e)}blur(){this.#e.blur()}};customElements.get(oe.tagName)||customElements.define(oe.tagName,oe);var Co=`jo-radio-group {
  display: inline-flex;
  flex-direction: column;
  gap: var(--spacing-2);
}

jo-radio-group[orientation='horizontal'] {
  flex-direction: row;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--spacing-3);
}

jo-radio-group[variant='chips'] {
  flex-direction: row;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--jo-radio-chip-group-gap);
}

jo-radio-group[disabled] {
  opacity: var(--jo-disabled-opacity);
  pointer-events: none;
}
`;var yo=new CSSStyleSheet;yo.replaceSync(Co);var ft="jo-radio",ge="data-jo-radio-group-variant",re=class extends HTMLElement{static tagName="jo-radio-group";static observedAttributes=["name","value","disabled","variant"];#o=null;connectedCallback(){l(yo),this.hasAttribute("role")||this.setAttribute("role","radiogroup"),this.addEventListener("change",this.#t),this.addEventListener("keydown",this.#r),this.#o=new MutationObserver(()=>this.#a()),this.#o.observe(this,{childList:!0,subtree:!0,attributes:!0,attributeFilter:["value","checked","disabled","variant"]}),this.#a()}disconnectedCallback(){this.removeEventListener("change",this.#t),this.removeEventListener("keydown",this.#r),this.#o?.disconnect(),this.#o=null}attributeChangedCallback(){this.#a()}get value(){return this.getAttribute("value")??""}set value(e){this.setAttribute("value",e)}get name(){return this.getAttribute("name")??""}set name(e){this.setAttribute("name",e)}#e(){return Array.from(this.querySelectorAll(ft))}#a(){let e=this.getAttribute("name"),t=this.getAttribute("value"),a=this.hasAttribute("disabled"),o=this.getAttribute("variant"),s=this.#e();for(let d of s){e!==null&&d.getAttribute("name")!==e&&d.setAttribute("name",e);let u=d.getAttribute(ge);u!==null&&d.getAttribute("variant")!==u&&(d.removeAttribute(ge),u=null);let be=u!==null||!d.hasAttribute("variant");o!==null&&be&&d.getAttribute("variant")!==o?(d.setAttribute("variant",o),d.setAttribute(ge,o)):o===null&&u!==null&&(d.removeAttribute("variant"),d.removeAttribute(ge)),a&&!d.hasAttribute("disabled")&&d.setAttribute("disabled","");let Lo=t!==null&&d.getAttribute("value")===t;d.toggleAttribute("checked",Lo)}let n=s.findIndex(d=>d.hasAttribute("checked")),f=n>=0?n:0;s.forEach((d,u)=>{d.tabIndex=u===f?0:-1})}#t=e=>{let t=e.target;if(!(t instanceof HTMLElement)||t.tagName.toLowerCase()!==ft)return;e.stopImmediatePropagation();let a=t;if(!a.hasAttribute("checked"))return;let o=a.getAttribute("value")??"";this.getAttribute("value")!==o&&(this.setAttribute("value",o),this.dispatchEvent(new CustomEvent("change",{bubbles:!0,composed:!0,detail:{value:o}})))};#r=e=>{let t=e.key;if(t!=="ArrowRight"&&t!=="ArrowDown"&&t!=="ArrowLeft"&&t!=="ArrowUp")return;let a=this.#e().filter(u=>!u.hasAttribute("disabled"));if(a.length===0)return;let o=e.target;if(!(o instanceof HTMLElement))return;let s=o.closest(ft);if(!s)return;let n=a.indexOf(s);if(n<0)return;e.preventDefault();let d=a[(n+(t==="ArrowRight"||t==="ArrowDown"?1:-1)+a.length)%a.length];d.checked=!0,this.setAttribute("value",d.getAttribute("value")??""),d.focus(),this.dispatchEvent(new CustomEvent("change",{bubbles:!0,composed:!0,detail:{value:d.getAttribute("value")??""}}))}};customElements.get(re.tagName)||customElements.define(re.tagName,re);var ko=`:host {
  display: inline-block;
  width: 100%;
}

textarea {
  font: inherit;
  font-family: var(--jo-font);
  font-size: var(--text-sm);
  line-height: var(--text-sm--line-height);
  padding-block: var(--spacing-1);
  padding-inline: var(--jo-input-padding-x);
  width: 100%;
  border-radius: var(--input-radius);
  border: var(--border-width) solid var(--jo-input-border);
  background: var(--jo-input-bg);
  color: var(--jo-input-fg);
  transition: var(--transition-all);
  box-sizing: border-box;
  resize: vertical;
  display: block;
  outline: var(--jo-focus-ring-width) solid transparent;
  outline-offset: var(--jo-focus-ring-offset);

  &::placeholder {
    color: var(--jo-input-fg-placeholder);
  }

  &:hover:not([disabled]):not([readonly]) {
    background: var(--jo-input-bg-hover);
  }

  &:focus-visible {
    outline-color: var(--jo-focus-ring-color);
  }

  &[disabled] {
    opacity: var(--jo-disabled-opacity);
    cursor: not-allowed;
  }

  &[readonly] {
    background: var(--jo-input-bg-readonly);
  }
}

/* \u2500\u2500\u2500 Sizes (font + padding only \u2014 height controlled by \`rows\`) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

textarea[data-size='xs'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  padding-inline: var(--jo-input-padding-x-xs);
}

textarea[data-size='sm'] {
  font-size: var(--text-xs);
  line-height: var(--text-xs--line-height);
  padding-inline: var(--jo-input-padding-x-sm);
}

textarea[data-size='lg'] {
  font-size: var(--text-base);
  line-height: var(--text-base--line-height);
  padding-inline: var(--jo-input-padding-x-lg);
}

/* \u2500\u2500\u2500 Resize variants \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

textarea[data-resize='none'] {
  resize: none;
}
textarea[data-resize='horizontal'] {
  resize: horizontal;
}
textarea[data-resize='both'] {
  resize: both;
}

/* \u2500\u2500\u2500 Invalid \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500 */

:host([invalid]) textarea,
textarea[data-invalid='true'] {
  border-color: var(--jo-input-border-invalid);
  color: var(--jo-input-fg-invalid);
}

:host([invalid]) textarea:focus-visible,
textarea[data-invalid='true']:focus-visible {
  outline-color: var(--jo-input-focus-ring-color-invalid);
}
`;var Mo=new CSSStyleSheet;Mo.replaceSync(ko);var jo=4,Xr=new Set(["none","vertical","horizontal","both"]),Ao=["name","placeholder","autocomplete","minlength","maxlength","wrap","spellcheck","aria-label","aria-labelledby","aria-describedby"],Eo=["disabled","required","readonly"],se=class extends HTMLElement{static tagName="jo-textarea";static formAssociated=!0;static observedAttributes=["size","value","rows","resize","invalid",...Ao,...Eo];#o;#e;#a;#t="";constructor(){super(),this.#o=this.attachShadow({mode:"open",delegatesFocus:!0}),this.#o.adoptedStyleSheets=[i(),Mo],this.#e=document.createElement("textarea"),this.#e.setAttribute("part","textarea"),this.#o.appendChild(this.#e),this.#a=typeof this.attachInternals=="function"?this.attachInternals():null,this.#e.addEventListener("input",e=>{e.stopPropagation(),this.#t=this.#e.value,this.#a?.setFormValue(this.#t),this.dispatchEvent(new CustomEvent("input",{bubbles:!0,composed:!0,detail:{value:this.#t}}))}),this.#e.addEventListener("change",e=>{e.stopPropagation(),this.#t=this.#e.value,this.#a?.setFormValue(this.#t),this.dispatchEvent(new CustomEvent("change",{bubbles:!0,composed:!0,detail:{value:this.#t}}))})}get value(){return this.#t}set value(e){this.#t=e,this.#e.value=this.#t,this.#a?.setFormValue(this.#t)}connectedCallback(){let e=this.getAttribute("value");e!==null&&this.#t===""&&(this.#t=e),this.#r()}attributeChangedCallback(e){if(e==="value"){let t=this.getAttribute("value")??"";t!==this.#t&&(this.#t=t)}this.#r()}#r(){this.#e.dataset.size=this.getAttribute("size")??"default";let e=this.getAttribute("rows"),t=e===null?jo:Number(e);this.#e.rows=Number.isFinite(t)&&t>0?t:jo;let a=this.getAttribute("resize")??"vertical";this.#e.dataset.resize=Xr.has(a)?a:"vertical";for(let s of Ao){let n=this.getAttribute(s);n===null?this.#e.removeAttribute(s):this.#e.setAttribute(s,n)}for(let s of Eo)this.hasAttribute(s)?this.#e.setAttribute(s,""):this.#e.removeAttribute(s);let o=this.hasAttribute("invalid");this.#e.dataset.invalid=o?"true":"false",o?this.#e.setAttribute("aria-invalid","true"):this.#e.removeAttribute("aria-invalid"),this.#e.value!==this.#t&&(this.#e.value=this.#t),this.#a?.setFormValue(this.#t)}focus(e){this.#e.focus(e)}blur(){this.#e.blur()}};customElements.get(se.tagName)||customElements.define(se.tagName,se);window.joToast=nt;export{B as JoAlert,q as JoAlertDescription,O as JoAlertTitle,V as JoAvatar,L as JoBadge,g as JoButton,b as JoButtonGroup,z as JoCard,N as JoCardAction,R as JoCardContent,D as JoCardDescription,F as JoCardFooter,P as JoCardHeader,H as JoCardTitle,v as JoCheckbox,w as JoCollapsible,S as JoCollapsibleTrigger,k as JoDropdown,j as JoDropdownGroup,C as JoDropdownItem,A as JoDropdownLabel,E as JoDropdownSeparator,y as JoDropdownSubmenu,T as JoEmptyState,U as JoForm,J as JoFormField,h as JoIcon,W as JoInput,G as JoInputAddon,Z as JoInputDescription,X as JoInputErrorMessage,K as JoInputGroup,_ as JoLabel,Q as JoNativeSelect,ae as JoPageShell,$ as JoPageShellContent,Y as JoPageShellNav,ee as JoPageShellResizer,te as JoPageShellSidebar,oe as JoRadio,re as JoRadioGroup,M as JoSpinner,I as JoSwitch,se as JoTextarea,x as JoToast,p as JoToastHost,i as baseSheet,nt as joToast};
/*! Bundled license information:

lucide/dist/esm/icons/arrow-down.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/arrow-left.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/arrow-right.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/arrow-up.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/banana.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/bell.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/bold.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/check.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/chevron-down.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/chevron-right.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/circle-alert.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/circle-check-big.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/circle-dot.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/circle-x.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/clock.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/combine.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/download.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/ellipsis.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/external-link.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/file-text.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/funnel.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/house.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/inbox.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/info.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/italic.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/layout-dashboard.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/layout-list.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/loader-circle.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/lock.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/minus.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/moon.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/mouse-pointer.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/paintbrush-vertical.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/palette.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/plus.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/rows-3.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/search.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/shapes.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/settings.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/square-check.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/square-pen.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/square-stack.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/square.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/strikethrough.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/sun.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/tag.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/text-cursor-input.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/toggle-right.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/triangle-alert.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/type.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/underline.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/upload.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/user.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/icons/x.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)

lucide/dist/esm/lucide.mjs:
  (**
   * @license lucide v1.14.0 - ISC
   *
   * This source code is licensed under the ISC license.
   * See the LICENSE file in the root directory of this source tree.
   *)
*/
//# sourceMappingURL=jo-ui.js.map
