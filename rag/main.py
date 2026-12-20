import os
import io
import base64
from pathlib import Path
import sys
from urllib import request
from dotenv import load_dotenv
from langchain_openai import OpenAIEmbeddings, ChatOpenAI
from langchain_community.vectorstores import Chroma
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.prompts import ChatPromptTemplate

import pdfplumber
from pptx import Presentation
from docx import Document
import pypdfium2 as pdfium
from typing import List
from fastapi import FastAPI, Form, File, UploadFile, Body, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from scache import set_cache_entry, search_cache

# load environment variables from .env.local
# __file__ is the current file. .parent gets the folder
# .parent.parent moves up one level
env_path = Path(__file__).resolve().parent.parent / '.env.local'

# load the specific file
load_dotenv(dotenv_path=env_path)


# get variable
openai_api_key = os.getenv("OPENAI_API_KEY")

if not openai_api_key:
    print("OPENAI_API_KEY is not accessible from this file.")
    sys.exit(1)

# OCR fallback settings for scanned/image-only PDFs (no embedded text layer)
OCR_MODEL = "gpt-4o-mini"
MAX_OCR_PAGES = 10

# model used only by the OCR fallback (picks up OPENAI_API_KEY from the environment)
ocr_model = ChatOpenAI(model_name=OCR_MODEL)


app = FastAPI()

origins = [
    "http://localhost:3000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

model = ChatOpenAI(model_name="gpt-4", temperature=0.7)


@app.get("/")
def root():
    return {"Hello" : "world"}

# initialize OpenAI embeddings
embeddings = OpenAIEmbeddings()

# create chunking function using RecursiveCharacterTextSplitter
text_splitter = RecursiveCharacterTextSplitter(
    chunk_size=1000,
    chunk_overlap=200
)

# create the vector database using Chroma from LangChain
vector_store = Chroma(
    embedding_function=embeddings,
    persist_directory="./chroma_db"
)

# extract text from a pdf
def extract_text_from_pdf(file_bytes):
    text_content = ""
    # Wrap bytes in BytesIO so that it looks like a file to the library
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        for page in pdf.pages:
            text = page.extract_text()
            if text:
                text_content += text + "\n"

    return text_content


# extract text from a pptx
def extract_text_from_pptx(file_bytes):
    text_content = ""
    # laod presentation from bytes
    presentation = Presentation(io.BytesIO(file_bytes))

    for slide in presentation.slides:
        # Iterate through all "shapes" (text boxes, titles, etc.) on the slide
        for shape in slide.shapes:
            if hasattr(shape, "text"):
                text_content += shape.text + "\n"

    return text_content


# extract text from a docx (paragraphs + tables)
def extract_text_from_docx(file_bytes):
    text_content = ""
    document = Document(io.BytesIO(file_bytes))

    for paragraph in document.paragraphs:
        if paragraph.text.strip():
            text_content += paragraph.text + "\n"

    # tables are not covered by document.paragraphs, so iterate them explicitly
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            line = " | ".join(cell for cell in cells if cell)
            if line:
                text_content += line + "\n"

    return text_content


# extract text from plain-text files (.txt, .md)
def extract_text_from_plain(file_bytes):
    return file_bytes.decode("utf-8", errors="replace")


# OCR fallback: render PDF pages to images and transcribe them with OpenAI vision.
# Used for scanned/image-only PDFs that have no embedded text layer.
def ocr_pdf_pages(file_bytes, max_pages=MAX_OCR_PAGES):
    pdf = pdfium.PdfDocument(io.BytesIO(file_bytes))
    text_parts = []

    try:
        page_count = min(len(pdf), max_pages)
        for page_index in range(page_count):
            pil_image = pdf[page_index].render(scale=2).to_pil()

            buffer = io.BytesIO()
            pil_image.save(buffer, format="PNG")
            image_b64 = base64.b64encode(buffer.getvalue()).decode("utf-8")

            messages = [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Transcribe all visible text on this scanned document page, preserving the original structure and order. If the page contains no readable text, return an empty string.",
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{image_b64}"},
                        },
                    ],
                }
            ]

            page_text = ocr_model.invoke(messages).content or ""
            if page_text.strip():
                text_parts.append(page_text)
    finally:
        pdf.close()

    return "\n".join(text_parts)


# extract text from a pdf, falling back to OCR when no embedded text is found
def extract_text_from_pdf_with_fallback(file_bytes):
    text_content = extract_text_from_pdf(file_bytes)

    if text_content.strip():
        return text_content

    print("PDF has no embedded text layer; attempting OCR fallback")
    return ocr_pdf_pages(file_bytes)


# map file extension -> extractor; add new supported formats here
TEXT_EXTRACTORS = {
    ".pdf": extract_text_from_pdf_with_fallback,
    ".pptx": extract_text_from_pptx,
    ".docx": extract_text_from_docx,
    ".txt": extract_text_from_plain,
    ".md": extract_text_from_plain,
}

SUPPORTED_EXTENSIONS = ", ".join(sorted(TEXT_EXTRACTORS.keys()))


@app.post("/api/create-study-buddy")
async def create_study_buddy(
    title: str = Form(...), 
    description: str = Form(...), 
    category: str = Form(...), 
    files: List[UploadFile] = File(...),
    buddyId: str = Form(...)
):
    print(f"The received buddyId is {buddyId}")
    total_chunks = 0
    file_results = []

    # chunk each file instead of the entire text to preserve context
    for file in files:
        filename = file.filename
        extension = os.path.splitext(filename)[1].lower()
        extractor = TEXT_EXTRACTORS.get(extension)

        # unsupported formats are reported instead of being silently skipped
        if extractor is None:
            file_results.append({
                "filename": filename,
                "status": "unsupported",
                "chunks": 0,
                "reason": f"Unsupported file type '{extension}'. Supported types: {SUPPORTED_EXTENSIONS}",
            })
            continue

        try:
            file_bytes = await file.read()
            print(f"Indexing {filename} ({extension})")

            file_content = extractor(file_bytes)

            if not file_content or not file_content.strip():
                file_results.append({
                    "filename": filename,
                    "status": "failed",
                    "chunks": 0,
                    "reason": "No extractable text found in this file",
                })
                continue

            # split file_content into chunks
            chunks = text_splitter.split_text(file_content)

            # create metadata
            metadata = [{"buddy_id": buddyId, "chunk_index": i} for i in range(len(chunks))] # make sure that the length of chunks is the same as the length of the metadata

            # add to the vector database
            if chunks:
                vector_store.add_texts(texts=chunks, metadatas=metadata)
                total_chunks += len(chunks)
                file_results.append({
                    "filename": filename,
                    "status": "indexed",
                    "chunks": len(chunks),
                })
            else:
                file_results.append({
                    "filename": filename,
                    "status": "failed",
                    "chunks": 0,
                    "reason": "File produced no chunks",
                })

        except Exception as e:
            print(f"Error processing {filename}", e)
            file_results.append({
                "filename": filename,
                "status": "failed",
                "chunks": 0,
                "reason": str(e),
            })

    indexed_count = sum(1 for result in file_results if result["status"] == "indexed")

    if not files or indexed_count == 0:
        status = "error"
    elif indexed_count == len(files):
        status = "success"
    else:
        status = "partial"

    return {
        "status": status,
        "buddy_id": buddyId,
        "chunks_count": total_chunks,
        "files": file_results,
    }


# Chat Request Template
class ChatRequest(BaseModel):
    question: str
    buddy_id: str # To find chunks that correspond to the study bot


# chat request endpoint
@app.post("/api/chat")
async def chat_request(request: ChatRequest):
    print(f"Question: {request.question} with Buddy with ID {request.buddy_id}")

    query = request.question

    # first check if the question is in the semantic cache
    result = search_cache(prompt=query, buddy_id=request.buddy_id)

    if result["success"]:
        # cache hit, return response
        response = result["response"].data[0].response

        print("Success: True, Cached: True")

        return {
            "response": response, "cached_response": True
        }


    # convert the query to an embedding and search for the 3 most relevant chunks
    
    results = vector_store.similarity_search(query=query, k=3, filter={"buddy_id": request.buddy_id})

    if not results:
        return {"error": "Could not find any chunks related to your question"}
    
    
    # combine the retrieved chunks into 1 string
    context_text = "\n\n---\n\n".join([doc.page_content for doc in results])


    # Engineer a prompt
    system_prompt = """
    You are an AI assistant that is a study buddy. You use your pre-existing knowledge as well as context provided
    to you to accurately answer queries made by a user. The context you receive will come from documents uploaded by the
    user related to the topic that they want the study buddy to help them with. If the user's query is not plausible or
    is inappropriate, say that you are unable to help.

    If the user's query is a simple question like a 'yes or no' or other type of simple question, then a simple
    response will be sufficient. However, most of the user's querys will be asking what something is and explaining
    it to them. So it is important to be very detailed in your answer and give the user a good understanding
    of the query.

    ------
    Context: {context_text}
    ---
    Query: {query}
    """

    prompt_template = ChatPromptTemplate.from_template(system_prompt)
    prompt = prompt_template.format(context_text=context_text, query=request.question)

    # Generate the answer using OpenAI
    response_text = model.invoke(prompt)

    # save the response
    response = response_text.content

    # since this response was retrieved from the LLM, store it in cache
    result = set_cache_entry(prompt=query, response=response, buddy_id=request.buddy_id)

    print("Success: True, Cached: False")

    return {
        "response": response, "cached_response": False, "cache_success": result["success"]
    }
    




# temp
@app.post("/api/test-endpoint")
def testing_post(text: str = Body(...), number: int = Body(...)):
    print(f"The text received is:\n{text}\nWith number: {number}")
    return True