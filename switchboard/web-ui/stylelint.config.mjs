const allowed = ["/^var\\(--/", "0", "inherit", "currentColor", "transparent", "auto"];

export default {
  plugins: ["stylelint-declaration-strict-value"],
  ignoreFiles: ["**/tokens.css"],
  rules: {
    "scale-unlimited/declaration-strict-value": [
      [
        "/color$/",
        "background-color",
        "border-color",
        "fill",
        "/^(margin|padding|gap|inset)/",
        "border-radius",
      ],
      { ignoreValues: allowed, ignoreFunctions: false, disableFix: true },
    ],
    "declaration-no-important": true,
    "color-no-hex": true,
  },
};
