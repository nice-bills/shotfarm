// Node 24+ removed buffer.SlowBuffer, which avsc (a transitive dependency of
// arlocal 1.1.66) still uses at import time. Restore the constructor so the
// local test gateway starts on current Node. Used only for `npx arlocal`:
//   NODE_OPTIONS="--require ./arweave/arlocal-shim.cjs" npx arlocal
const buffer = require("node:buffer");

if (typeof buffer.SlowBuffer !== "function") {
  buffer.SlowBuffer = function SlowBuffer(size) {
    return Buffer.allocUnsafeSlow(size);
  };
}
