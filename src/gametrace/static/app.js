const uploadForm = document.querySelector("#upload-form");

if (uploadForm) {
  uploadForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const status = document.querySelector("#upload-status");
    status.textContent = "Validating evidence…";
    const response = await fetch("/api/v1/runs", { method: "POST", body: new FormData(uploadForm) });
    const body = await response.json();
    if (!response.ok) {
      const detail = Array.isArray(body.detail) ? body.detail.map((x) => `line ${x.line}: ${x.message}`).join(" · ") : body.detail;
      status.textContent = detail || "Upload failed.";
      return;
    }
    window.location.assign(`/runs/${body.id}`);
  });
}

document.querySelectorAll("[data-analyze]").forEach((button) => {
  button.addEventListener("click", async () => {
    const status = document.querySelector("#analysis-status");
    status.textContent = "Analysis running…";
    button.disabled = true;
    const response = await fetch(`/api/v1/runs/${button.dataset.analyze}/analyze`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ use_llm: button.dataset.useLlm === "true" }),
    });
    if (!response.ok) {
      status.textContent = "Analysis failed. Inspect the API response.";
      button.disabled = false;
      return;
    }
    window.location.reload();
  });
});

document.querySelectorAll("[data-feedback]").forEach((button) => {
  button.addEventListener("click", async () => {
    const response = await fetch(`/api/v1/findings/${button.dataset.feedback}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ review_status: button.dataset.review }),
    });
    if (response.ok) window.location.reload();
  });
});
