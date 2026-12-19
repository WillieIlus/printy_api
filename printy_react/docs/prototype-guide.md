# Prototype guide

## Local demo accounts

Open the app and choose **Explore the demo**. Select Buyer, Manager, Printer, or Admin; the switcher is clearly labeled as a local demo control, not real authentication. Use the role menu in the application header to switch views.

## Scenarios

Use **Demo controls** in the workspace header to load a scenario, including successful order, quote revision, artwork correction, payment pending/timeout/failed, printer rejection, production delay, quality failure, rework, delivery failure, and cancelled request. Loading a scenario resets the local dataset to its corresponding consistent example. Use **Reset demo data** to restore the starter records.

On a job detail, choose **Follow job** to keep its current stage, status, and history in view. Open a second tab on the same prototype, switch to another demo role, and progress the same job; the first tab receives local browser updates. This demonstrates shared job visibility only—there is no server-side realtime service.

## Local state

State is stored in the browser under `printy-prototype-state-v1`. It contains fictional operational demonstration records only. Reset it from the Demo controls panel or browser storage. Do not put real customer or payment data into this prototype.

## Important limitations

This is an isolated Nuxt mock prototype. It makes no backend, M-Pesa, email, SMS, storage, printer, or delivery calls. File uploads create simulated file/version records only. Scenario data and financial values are fictional. The frontend role switch is not security. Consult `backend-evidence.md` and `product-decisions.md` before integrating with the API.
