# Image Hub WS API (FastAPI)

A FastAPI backend for searching images, downloading datasets, basic image editing, OpenAI Vision Q&A, image generation/editing, dataset export, and **WebSocket streaming** for faster interactive responses.

---

### 1) Create venv + install

pip install -r requirements.txt

---

### Run
uvicorn app.main:app --reload

---

## Connect WebSocket
### Use Postman WebSocket or any WS client:

ws://127.0.0.1:8000/ws

Common WS Response Types

started

progress

result

error

cancelled

1) Ping / Health
{"action":"ping"}
{"action":"health"}
2) Search (WS)
{"action":"search","job_id":"job-search-1","q":"cats","provider":"unsplash","limit":5}
3) Download with progress + cancel

Start:

{
  "action":"download",
  "job_id":"job-001",
  "folder":"cats_ws",
  "items":[
    {
      "provider":"unsplash",
      "id":"7GX5aICb5i4",
      "page_url":"https://unsplash.com/photos/brown-tabby-cat-7GX5aICb5i4",
      "image_url":"https://images.unsplash.com/photo-1543852786-1cf6624b9987?ixid=..."
    }
  ]
}

Cancel (send while running):

{"action":"cancel","job_id":"job-001"}
4) Edit (WS) (IMPORTANT: use action_name)
{
  "action":"edit",
  "job_id":"job-edit-1",
  "image_path":"storage/images/cats_ws/unsplash_7GX5aICb5i4.jpg",
  "action_name":"resize",
  "width":512,
  "height":512
}
5) Vision Ask (WS)
{
  "action":"vision_ask",
  "job_id":"job-vision-1",
  "image_path":"storage/images/cats_ws/unsplash_7GX5aICb5i4.jpg",
  "question":"Describe this image briefly."
}
6) Vision Batch (WS) + cancel
{
  "action":"vision_batch",
  "job_id":"job-vbatch-1",
  "folder":"cats_ws",
  "question":"Describe the image in one sentence."
}

Cancel:

{"action":"cancel","job_id":"job-vbatch-1"}
7) Image Generate Save (WS)
{
  "action":"image_generate",
  "job_id":"job-gen-1",
  "prompt":"A cute cat wearing sunglasses",
  "size":"1024x1024",
  "folder":"generated",
  "filename":"cat.png"
}
8) Image Generate Raw (WS)

Returns base64:

{
  "action":"image_generate_raw",
  "job_id":"job-genraw-1",
  "prompt":"A futuristic cat in cyberpunk style",
  "size":"1024x1024",
  "format":"png"
}
9) Recreate From Dataset (WS)
{
  "action":"image_recreate_from_dataset",
  "job_id":"job-recreate-1",
  "folder":"cats_ws",
  "index":0,
  "out_folder":"recreated"
}
10) OpenAI Image Edit (WS)
{
  "action":"image_edit",
  "job_id":"job-oedit-1",
  "image_path":"storage/images/cats_ws/unsplash_7GX5aICb5i4.jpg",
  "instruction":"Make it look like a watercolor painting.",
  "out_folder":"edited",
  "out_filename":"watercolor.png"
}
11) Datasets Export / Download (WS)

Export:

{"action":"datasets_export","job_id":"job-exp-1","folder":"cats_ws","zip_name":"cats_ws.zip"}

Download zip over WS as base64:

{"action":"datasets_download","job_id":"job-dlzip-1","zip_name":"cats_ws.zip"}
Storage layout

storage/images/<folder>/...

storage/images/<folder>/metadata.json

storage/exports/<zip_name>.zip