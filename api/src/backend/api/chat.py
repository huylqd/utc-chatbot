import logging
import os
import re
import sys
from datetime import datetime
from typing import List, Dict, Optional

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query, status, Header, Depends
from langchain_core.messages import HumanMessage, AIMessage

# Add the parent directory to sys.path to import our agent
print(os.path.abspath(__file__))
sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

#from ...agent.supervisor_agent import ReActGraph
from src.agent.supervisor_agent import ReActGraph
from src.rag.tool import clear_last_rag_sources, get_last_rag_sources
from src.score.database import Database
from src.score.models import ScoreFilter

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize agent once
agent = ReActGraph()
agent.create_graph()
agent.print_mermaid()

from ..db.mongodb import MongoDB, mongodb
from ..models.chat import (
    ConversationCreate,
    ConversationResponse,
    ConversationUpdate,
    MessageCreate,
    MessageResponse, QuickMessageResponse, MessageQuickChat
)
from ..models.user import UserResponse
from ..models.responses import BaseResponse
from ..auth.dependencies import require_auth
from .rate_limit import check_rate_limit
from ..services.department_filter import DepartmentFilterService
from ..services.attachment_rag_service import get_attachment_rag_service

router = APIRouter()
MAX_MEMORY_TURNS = 5
MAX_MEMORY_MESSAGES = MAX_MEMORY_TURNS * 2

# Agent already initialized above, no need to recreate

# Helper function to check if ObjectId is valid
def validate_object_id(id: str):
    if not ObjectId.is_valid(id):
        raise HTTPException(status_code=400, detail=f"Invalid ID format: {id}")
    return ObjectId(id)


# Helper function to estimate token count for rate limiting
def estimate_token_count(prompt_text: str, response_text: str) -> int:
    """
    Ước tính số token được sử dụng trong một cuộc hội thoại
    
    Args:
        prompt_text: Nội dung tin nhắn của người dùng
        response_text: Nội dung phản hồi của AI
        
    Returns:
        Ước tính tổng số token
    """
    # Một cách ước tính đơn giản: ~4 ký tự = 1 token (thực tế phụ thuộc vào tokenizer)
    prompt_tokens = len(prompt_text) // 4
    response_tokens = len(response_text) // 4
    
    # Thêm một overhead cho các token đặc biệt và context
    overhead = 100
    
    return prompt_tokens + response_tokens + overhead


def normalize_message_content(content):
    """Normalize LangChain/Gemini content variants to plain text."""
    if isinstance(content, list):
        if len(content) > 0 and isinstance(content[0], dict) and "text" in content[0]:
            return "".join([part.get("text", "") for part in content if isinstance(part, dict)])
        return " ".join([str(part) for part in content])
    if not isinstance(content, str):
        return str(content)
    return content


def limited_memory_context(messages: List, max_messages: int = MAX_MEMORY_MESSAGES) -> List:
    return messages[-max_messages:] if len(messages) > max_messages else messages


def score_source() -> List[Dict]:
    return [{
        "title": "Cơ sở dữ liệu điểm sinh viên",
        "department": "Hệ thống đào tạo",
        "type": "database",
        "excerpt": "Dữ liệu điểm được truy xuất theo tài khoản đã xác thực.",
    }]


def extract_student_code(content: str, fallback_code: Optional[str] = None) -> Optional[str]:
    match = re.search(r"\b(?:[A-Z]{2}\d{6}|\d{7,10})\b", content or "", re.IGNORECASE)
    if match:
        return match.group(0).upper()
    return fallback_code.upper() if fallback_code else None


def extract_semester(content: str) -> Optional[str]:
    match = re.search(r"\b(?:ki|k)[1-4][-_]\d{4}[-_]\d{4}\b", content or "", re.IGNORECASE)
    if not match:
        return None
    return match.group(0).lower().replace("_", "-")


def is_personal_score_query(content: str) -> bool:
    text = (content or "").lower()
    if any(keyword in text for keyword in ["bảng điểm", "bang diem", "tra điểm", "tra diem", "xem điểm", "xem diem"]):
        return True
    if "gpa" in text or "kết quả học tập" in text or "ket qua hoc tap" in text:
        return True
    personal_words = ["của em", "cua em", "của tôi", "cua toi", "của mình", "cua minh", "sinh viên", "sinh vien"]
    return "điểm" in text and any(word in text for word in personal_words)


def get_user_role(current_user: dict) -> str:
    return (current_user or {}).get("role", "user")


def is_score_admin(current_user: dict) -> bool:
    return get_user_role(current_user) in {"admin", "staff"}


def get_user_student_code(current_user: dict) -> Optional[str]:
    code = (current_user or {}).get("student_code")
    return code.upper() if code else None


def authorize_score_lookup(
    requested_student_code: Optional[str],
    current_user: dict,
) -> tuple[Optional[str], Optional[str]]:
    own_student_code = get_user_student_code(current_user)

    if is_score_admin(current_user):
        if not requested_student_code:
            return None, "Bạn vui lòng cung cấp mã sinh viên để tra cứu điểm."
        return requested_student_code.upper(), None

    if not own_student_code:
        return None, "Tài khoản của bạn chưa được gắn mã sinh viên nên chưa thể tra cứu điểm."

    if not requested_student_code:
        return own_student_code, None

    requested_student_code = requested_student_code.upper()
    if requested_student_code != own_student_code:
        return None, "Bạn chỉ được tra cứu điểm của chính mình."

    return own_student_code, None


def format_scores_response(student_code: str, scores) -> str:
    if not scores:
        return f"Không tìm thấy điểm cho sinh viên {student_code}."

    student = scores[0].student
    lines = [
        f"**Bảng điểm sinh viên {student.student_code} - {student.student_name} ({student.student_class or 'Chưa có lớp'})**",
        "",
        f"Tìm thấy {len(scores)} học phần.",
        "",
        "| STT | Học phần | Số tín | TK1 | TK2 | Cuối kỳ | Tổng kết | Điểm chữ | Học kỳ |",
        "|---:|---|---:|---:|---:|---:|---:|---|---|",
    ]

    total_weighted = 0.0
    total_credits = 0
    for index, score in enumerate(scores, start=1):
        credits = score.subject.subject_credits or 0
        total = score.score_over_rall or 0
        total_weighted += total * credits
        total_credits += credits
        lines.append(
            "| {stt} | {subject} | {credits} | {first} | {second} | {final} | {total} | {letter} | {semester} |".format(
                stt=index,
                subject=score.subject.subject_name,
                credits=credits,
                first=score.score_first if score.score_first is not None else "",
                second=score.score_second if score.score_second is not None else "",
                final=score.score_final if score.score_final is not None else "",
                total=score.score_over_rall if score.score_over_rall is not None else "",
                letter=score.score_text or "",
                semester=score.semester or "",
            )
        )

    if total_credits:
        lines.extend(["", f"Điểm trung bình theo tín chỉ: **{round(total_weighted / total_credits, 2)}**."])

    return "\n".join(lines)


async def handle_score_query_if_needed(
    content: str,
    current_user: dict,
    student_code: Optional[str] = None,
) -> Optional[str]:
    if not is_personal_score_query(content):
        return None

    requested_student_code = extract_student_code(content, student_code)
    resolved_student_code, error_message = authorize_score_lookup(requested_student_code, current_user)
    if error_message:
        return error_message

    db = Database()
    try:
        scores = await db.get_scores(
            ScoreFilter(
                student_code=resolved_student_code,
                semester=extract_semester(content),
            )
        )
        return format_scores_response(resolved_student_code, scores)
    except Exception as exc:
        logger.error(f"Score lookup failed for {resolved_student_code}: {exc}", exc_info=True)
        return f"Không thể tra cứu điểm cho sinh viên {resolved_student_code}: {exc}"
    finally:
        await db.close()


@router.get("/conversations/all", response_model=BaseResponse[List[ConversationResponse]])
async def get_all_conversations(
        skip: int = Query(0, ge=0),
        limit: int = Query(20, ge=1, le=100),
        current_user = Depends(require_auth)
):
    cursor = mongodb.db.conversations.find(
        {}
    ).sort("updated_at", -1).skip(skip).limit(limit)

    conversations = []
    async for conv in cursor:
        # Count messages for this conversation
        response_data = ConversationResponse(
            _id=str(conv["_id"]),
            user_id=str(conv["user_id"]),
            title=conv["title"],
            created_at=conv["created_at"],
            updated_at=conv["updated_at"],
        )
        conversations.append(response_data)

    return BaseResponse(
        statusCode=status.HTTP_200_OK,
        message="Conversations retrieved successfully",
        data=conversations
    )

@router.get("/conversations", response_model=BaseResponse[List[ConversationResponse]])
async def get_conversations_of_user(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user = Depends(require_auth)
):
    """Get all conversations for a user"""
    # Kiểm tra nếu current_user là dict hoặc UserResponse
    if isinstance(current_user, dict):
        user_id = current_user.get("_id") or current_user.get("user_id")
    else:
        user_id = current_user._id
        
    user_id_obj = validate_object_id(user_id)

    conversations = []

    if user_id_obj is None:
        return BaseResponse(
            statusCode=status.HTTP_200_OK,
            message="Conversations retrieved successfully",
            data=conversations
        )
    
    cursor = mongodb.db.conversations.find(
        {"user_id": user_id_obj}
    ).sort("updated_at", -1).skip(skip).limit(limit)

    async for conv in cursor:
        # Count messages for this conversation
        # Fetch first user message as preview
        first_message = await mongodb.db.messages.find_one(
            {"conversation_id": conv["_id"], "is_user": True},
            sort=[("created_at", 1)]
        )
        
        preview = ""
        if first_message:
            # Get full first user message (no truncation)
            preview = first_message.get("content", "")
        
        response_data = ConversationResponse(
            _id = str(conv["_id"]),
            user_id = str(conv["user_id"]),
            title = conv["title"],
            created_at = conv["created_at"],
            updated_at = conv["updated_at"],
            preview = preview  # Include preview
        )
        conversations.append(response_data)
    
    return BaseResponse(
        statusCode=status.HTTP_200_OK,
        message="Conversations retrieved successfully",
        data=conversations
    )

@router.post("/conversations", response_model=BaseResponse[ConversationResponse])
async def create_conversation(
    conversation: ConversationCreate,
    current_user = Depends(require_auth)
):
    logger.info(f"Creating conversation: {conversation.title}")
    """Create a new conversation"""
    user_id_obj = validate_object_id(conversation.user_id)
    
    now = datetime.utcnow()
    new_conversation = {
        "user_id": user_id_obj,
        "title": conversation.title,
        "created_at": now,
        "updated_at": now
    }

    collection = mongodb.db.conversations
    if collection is None:
        logger.info("Error: Collection object is None!")
    else:
        logger.info(f"Collection object: {collection}")

    result = await mongodb.db.conversations.insert_one(new_conversation)
    logger.info("conv id: ", result)

    conversation_id = result.inserted_id
    
    created_conversation = await mongodb.db.conversations.find_one({"_id": conversation_id})

    logger.info("Created conv")
    logger.info(created_conversation)

    response_data = ConversationResponse(
        _id=str(created_conversation["_id"]),
        user_id=str(created_conversation["user_id"]),
        title= created_conversation["title"],
        created_at = created_conversation["created_at"],
        updated_at = created_conversation["updated_at"],
    )
    
    return BaseResponse(
        statusCode=status.HTTP_201_CREATED,
        message="Conversation created successfully",
        data=response_data
    )

@router.put("/conversations/{conversation_id}", response_model=BaseResponse[ConversationResponse])
async def update_conversation(
    conversation_id: str,
    conversation: ConversationUpdate,
    current_user = Depends(require_auth)
):
    """Update a conversation's title"""
    conv_id = validate_object_id(conversation_id)

    result = await mongodb.db.conversations.update_one(
        {"_id": conv_id},
        {"$set": {"title": conversation.title, "updated_at": datetime.utcnow()}}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    updated_conversation = await mongodb.db.conversations.find_one({"_id": conv_id})

    response_data = ConversationResponse(
        _id=str(updated_conversation["_id"]),
        user_id=str(updated_conversation["user_id"]),
        title=updated_conversation["title"],
        created_at=updated_conversation["created_at"],
        updated_at=updated_conversation["updated_at"],
    )
    
    return BaseResponse(
        statusCode=status.HTTP_200_OK,
        message="Conversation updated successfully",
        data=response_data
    )

@router.delete("/conversations/{conversation_id}", response_model=BaseResponse)
async def delete_conversation(
    conversation_id: str,
    current_user = Depends(require_auth)
):
    """Delete a conversation and all its messages"""
    conv_id = validate_object_id(conversation_id)

    # First check if conversation exists
    conversation = await mongodb.db.conversations.find_one(
        {"_id": conv_id}
    )
    
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    # Delete all messages in the conversation
    await mongodb.db.messages.delete_many({"conversation_id": conv_id})
    
    # Delete the conversation
    await mongodb.db.conversations.delete_one({"_id": conv_id})
    
    return BaseResponse(
        statusCode=status.HTTP_200_OK,
        message="Conversation deleted successfully",
        data=None
    )

@router.get("/messages/{conversation_id}", response_model=BaseResponse[List[MessageResponse]])
async def get_messages_of_conversation(
    conversation_id: str,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100)
):
    """Get messages for a specific conversation"""
    conv_id = validate_object_id(conversation_id)

    # Check if conversation exists and belongs to the user
    conversation = await mongodb.db.conversations.find_one(
        {"_id": conv_id}
    )

    print("Conv:")
    print(conversation)
    
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    cursor = mongodb.db.messages.find(
        {"conversation_id": conv_id}
    ).sort("created_at", 1).skip(skip).limit(limit)
    
    messages = []
    async for msg in cursor:
        response_msg = MessageResponse(
            _id = str(msg["_id"]),
            content = msg["content"],
            is_user = msg["is_user"],
            created_at = msg["created_at"],
            attachments = msg.get("attachments", []),
            sources = msg.get("sources", [])
        )
        messages.append(response_msg)

    return BaseResponse(
        statusCode=status.HTTP_200_OK,
        message="Messages retrieved successfully",
        data=messages
    )


@router.post("/{conversation_id}/messages", response_model=BaseResponse[MessageResponse])
async def query_ai(
    conversation_id: str,
    message: MessageCreate,
    student_code: str = Header(None),
    current_user = Depends(require_auth)
):
    """Add a new message to a conversation and get AI response using memory-aware chat"""
    conv_id = validate_object_id(conversation_id)

    # Check if conversation exists and belongs to the user
    conversation = await mongodb.db.conversations.find_one(
        {"_id": conv_id}
    )

    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    # Lấy user_id của người dùng hiện tại để kiểm tra rate limit
    user_id = str(current_user.get("_id"))
    if not user_id:
        logger.error("User ID not found in current_user object")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User ID not found")
    student_code = current_user.get("student_code") or student_code
    
    # Get selected folder from message
    selected_folder = message.department
    
    # Detect query metadata department using existing logic
    from rag.retriever import analyze_query_for_metadata_filter
    query_metadata = analyze_query_for_metadata_filter(message.content)
    query_metadata_department = query_metadata.get('department') if query_metadata else None
    
    # Validate query scope based on folder selection
    is_allowed, reason = DepartmentFilterService.validate_query_scope(
        message.content, selected_folder, query_metadata_department
    )
    if not is_allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, 
            detail=reason
        )
    
    # Kiểm tra rate limit trước khi xử lý tin nhắn - không tính request ở đây
    # vì mỗi cặp câu hỏi và câu trả lời chỉ tính là 1 request
    allowed, error_message = await check_rate_limit(user_id, 0, count_as_request=False)  
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=error_message)
    
    now = datetime.utcnow()

    if student_code:
        logger.info(f"Student code: {student_code}")
        content = f"My student code is {student_code}. {message.content}"
    else:
        content = message.content

    logger.info(f"DEBUG QUERY_AI START - message.attachments received from frontend: type={type(message.attachments)}, value={message.attachments}")

    # ==================== NEW: Handle Attachments ====================
    attachment_objects = []
    augmented_content = content
    
    if message.attachments:
        # Get attachment RAG service
        attachment_rag_service = get_attachment_rag_service()
        
        # Build context from attachments
        attachment_context = await attachment_rag_service.build_context_from_attachments(
            query=content,
            file_ids=message.attachments,
            max_context_length=3000
        )
        
        # Augment content with attachment context
        if attachment_context:
            augmented_content = f"{content}\n\n[DOCUMENT CONTEXT]\n{attachment_context}"
        
        # Prepare attachment objects for DB storage
        for file_id in message.attachments:
            try:
                from ..services.file_service import FileManagementService
                file_service = FileManagementService(mongodb.db)
                file_metadata = await file_service.get_file_metadata(file_id)
                
                att_obj = {
                    "file_id": file_id,
                    "filename": file_metadata.get("original_filename", file_metadata.get("filename", "Unknown")),
                    "size": file_metadata.get("size", 0),
                    "mime_type": file_metadata.get("mime_type", "application/octet-stream"),
                    "status": "ready"
                }
                attachment_objects.append(att_obj)
            except KeyError as e:
                logger.error(f"KeyError fetching metadata field for {file_id}: {str(e)}", exc_info=True)
                # Fallback: save with minimal info
                attachment_objects.append({
                    "file_id": file_id,
                    "filename": "Unknown",
                    "size": 0,
                    "mime_type": "application/octet-stream",
                    "status": "failed"
                })
            except Exception as e:
                logger.error(f"❌ Could not load attachment metadata for {file_id}, error: {str(e)}", exc_info=True)
                # Fallback: save with minimal info
                attachment_objects.append({
                    "file_id": file_id,
                    "filename": "Unknown",
                    "size": 0,
                    "mime_type": "application/octet-stream",
                    "status": "failed"
                })
        
        logger.info(f"DEBUG - Final attachment_objects list to save: {attachment_objects}")
    # ================================================================

    # Create the user message
    new_message = {
        "conversation_id": conv_id,
        "content": message.content,
        "is_user": message.is_user,
        "created_at": now,
        "attachments": attachment_objects  # NEW: Store attachments
    }

    logger.info(f"DEBUG - new_message being saved to DB: {new_message}")

    await mongodb.db.messages.insert_one(new_message)

    # Update the conversation's updated_at timestamp
    await mongodb.db.conversations.update_one(
        {"_id": conv_id},
        {"$set": {"updated_at": now}}
    )

    # Get all previous messages from this conversation
    cursor = mongodb.db.messages.find(
        {"conversation_id": conv_id}
    ).sort("created_at", 1)
    
    # Convert DB messages to langchain message format
    conversation_history = []
    async for msg in cursor:
        if msg["is_user"]:
            conversation_history.append(HumanMessage(content=msg["content"]))
        else:
            conversation_history.append(AIMessage(content=msg["content"]))

    direct_score_response = None
    if not message.attachments:
        direct_score_response = await handle_score_query_if_needed(message.content, current_user, student_code)

    if direct_score_response is not None:
        ai_response = direct_score_response
        ai_sources = score_source()
    else:
        # Use the chat_with_memory method to get a response with context
        logger.info(f"Processing query with memory: {augmented_content[:100]}..., department: {selected_folder}")
        memory_context = limited_memory_context(conversation_history[:-1])
        clear_last_rag_sources()
        updated_history = await agent.chat_with_memory(memory_context, augmented_content, department=selected_folder)
        final_message = updated_history[-1]
        ai_response = normalize_message_content(final_message.content)
        ai_sources = getattr(final_message, "additional_kwargs", {}).get("sources") or get_last_rag_sources()
        if not ai_sources and attachment_objects:
            ai_sources = [
                {
                    "title": os.path.splitext(att.get("filename", "Tài liệu đính kèm"))[0],
                    "filename": att.get("filename"),
                    "type": att.get("mime_type", "file"),
                    "excerpt": "Nguồn từ tài liệu người dùng đã đính kèm trong cuộc trò chuyện.",
                }
                for att in attachment_objects
            ]
        
    logger.info(f"Agent response: {ai_response[:100]}...")

    now = datetime.utcnow()

    # Create the bot message in the database
    new_ai_message = {
        "conversation_id": conv_id,
        "content": ai_response,
        "is_user": False,
        "created_at": now,
        "attachments": [],  # Bot responses don't have attachments
        "sources": ai_sources
    }

    result = await mongodb.db.messages.insert_one(new_ai_message)

    # Update the conversation's updated_at timestamp
    await mongodb.db.conversations.update_one(
        {"_id": conv_id},
        {"$set": {"updated_at": now}}
    )

    created_message = await mongodb.db.messages.find_one({"_id": result.inserted_id})

    response_data = MessageResponse(
        _id=str(created_message["_id"]),
        content=created_message["content"],
        is_user=created_message["is_user"],
        created_at=created_message["created_at"],
        attachments=created_message.get("attachments", []),  # NEW: Include attachments
        sources=created_message.get("sources", [])
    )
    
    # Tính toán số token đã sử dụng và cập nhật rate limit
    estimated_tokens = estimate_token_count(augmented_content, ai_response)
    logger.info(f"Estimated token usage: {estimated_tokens}")
    logger.info(f"Updating rate limit for user ID: {user_id}")
    
    # Tính là một request khi hoàn thành cả cặp câu hỏi-trả lời
    token_result, token_error = await check_rate_limit(user_id, estimated_tokens, count_as_request=True)
    if not token_result:
        logger.warning(f"Token limit reached but continuing as request already processed: {token_error}")
    
    logger.info(f"Rate limit updated successfully")

    # Log conversation statistics to dashboard
    try:
        # Get message count for this conversation
        message_count = await mongodb.db.messages.count_documents({"conversation_id": conv_id})
        
        # Get username from current_user
        username = current_user.get("username", "unknown")
        conversation_title = conversation.get("title", "Untitled Conversation")
        
        # Create statistics log
        stat_data = {
            "conversation_id": str(conv_id),
            "user_id": user_id,
            "username": username,
            "title": conversation_title,
            "message_count": message_count,
            "tokens_used": estimated_tokens,
            "status": "Thành công",
            "created_at": now,
            "updated_at": now
        }
        
        # Insert into conversation_stats collection
        await mongodb.db.conversation_stats.insert_one(stat_data)
        logger.info(f"Logged conversation stat: user={username}, tokens={estimated_tokens}, messages={message_count}")
    except Exception as e:
        logger.error(f"Failed to log conversation statistics: {e}")
        # Don't fail the response if logging fails

    return BaseResponse(
        statusCode=status.HTTP_201_CREATED,
        message="Message created successfully",
        data=response_data
    )


@router.post("/department-query", response_model=BaseResponse[QuickMessageResponse])
async def department_specific_query(
    message: MessageQuickChat,
    department: str = Query(..., description="Department to query from"),
    student_code: str = Header(None),
    current_user = Depends(require_auth)
):
    """Query specific department using the new dual-signal GraphRAG system"""
    
    user_id = str(current_user.get("_id"))
    if not user_id:
        logger.error("User ID not found in current_user object")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User ID not found")
    student_code = current_user.get("student_code") or student_code
    
    # Rate limit check
    allowed, error_message = await check_rate_limit(user_id, 0, count_as_request=False)
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=error_message)
    
    try:
        # Add student code if provided
        content = message.content
        if student_code:
            logger.info(f"Student code: {student_code}")
            content = f"My student code is {student_code}. {content}"
        
        logger.info(f"Department query - Department: {department}")
        logger.info(f"Query: {content}")
        
        # Use agent to process the query with department parameter
        direct_score_response = await handle_score_query_if_needed(message.content, current_user, student_code)
        if direct_score_response is not None:
            result = [AIMessage(content=direct_score_response)]
            sources = score_source()
        else:
            clear_last_rag_sources()
            result = await agent.chat_with_memory([], content, department=department)
            sources = (
                getattr(result[-1], "additional_kwargs", {}).get("sources")
                if result else None
            ) or get_last_rag_sources()
        
        # Get the final response from agent
        if result and len(result) > 0:
            response_text = normalize_message_content(result[-1].content)
        else:
            response_text = "Không thể xử lý câu hỏi của bạn. Vui lòng thử lại."
        
        now = datetime.utcnow()
        response_data = QuickMessageResponse(
            content=response_text,
            created_at=now,
            sources=sources,
        )
        
        # Update rate limit
        estimated_tokens = estimate_token_count(content, response_text)
        token_result, token_error = await check_rate_limit(user_id, estimated_tokens, count_as_request=True)
        if not token_result:
            logger.warning(f"Token limit reached: {token_error}")
        
        return BaseResponse(
            statusCode=status.HTTP_200_OK,
            message="Department query completed successfully",
            data=response_data
        )
        
    except Exception as e:
        logger.error(f"Error in department query: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Department query failed: {str(e)}"
        )


@router.post("/quick-messages", response_model=BaseResponse[QuickMessageResponse])
async def quick_chat(
    message: MessageQuickChat,
    student_code: str = Header(None),
    current_user = Depends(require_auth)
):
    """Get a quick response without saving conversation history"""
    
    # Lấy user_id của người dùng hiện tại để kiểm tra rate limit
    user_id = str(current_user.get("_id"))
    if not user_id:
        logger.error("User ID not found in current_user object")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User ID not found")
    student_code = current_user.get("student_code") or student_code
    
    # Get selected folder from message
    selected_folder = message.department
    
    # Detect query metadata department using existing logic
    from rag.retriever import analyze_query_for_metadata_filter
    query_metadata = analyze_query_for_metadata_filter(message.content)
    query_metadata_department = query_metadata.get('department') if query_metadata else None
    
    # Validate query scope based on folder selection
    is_allowed, reason = DepartmentFilterService.validate_query_scope(
        message.content, selected_folder, query_metadata_department
    )
    if not is_allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, 
            detail=reason
        )
    
    # Kiểm tra rate limit trước khi xử lý tin nhắn - không tính request ở đây
    # vì mỗi cặp câu hỏi và câu trả lời chỉ tính là 1 request
    allowed, error_message = await check_rate_limit(user_id, 0, count_as_request=False)
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=error_message)
    
    # Create a single message for this quick chat
    conversation_history = [HumanMessage(content=message.content)]
    
    # Use the chat_with_memory method consistently with other endpoint
    logger.info(f"Processing quick query: {message.content}")
    logger.info(f"Student code: {student_code}")

    if student_code:
        logger.info(f"Student code: {student_code}")
        content = f"My student code is {student_code}. {message.content}"
    else:
        content = message.content

    direct_score_response = await handle_score_query_if_needed(message.content, current_user, student_code)
    if direct_score_response is not None:
        ai_response = direct_score_response
        sources = score_source()
    else:
        clear_last_rag_sources()
        response = await agent.chat_with_memory([], content)
        ai_response = normalize_message_content(response[-1].content)
        sources = getattr(response[-1], "additional_kwargs", {}).get("sources") or get_last_rag_sources()
    logger.info(f"Agent quick response: {ai_response}")
    
    now = datetime.utcnow()
    
    response_data = QuickMessageResponse(
        content=ai_response,
        created_at=now,
        sources=sources,
    )
    
    # Tính toán số token đã sử dụng và cập nhật rate limit
    estimated_tokens = estimate_token_count(content, ai_response)
    logger.info(f"Estimated token usage: {estimated_tokens}")
    logger.info(f"Updating rate limit for user ID: {user_id}")
    
    # Tính là một request khi hoàn thành cả cặp câu hỏi-trả lời
    token_result, token_error = await check_rate_limit(user_id, estimated_tokens, count_as_request=True)
    if not token_result:
        logger.warning(f"Token limit reached but continuing as request already processed: {token_error}")
    
    logger.info(f"Rate limit updated successfully")
    
    return BaseResponse(
        statusCode=status.HTTP_200_OK,
        message="Quick chat response generated successfully",
        data=response_data
    )


@router.post("/test-rag", response_model=BaseResponse[dict])
async def test_rag_endpoint(message: MessageQuickChat):
    """Test RAG functionality without authentication - FOR TESTING ONLY"""
    
    try:
        logger.info(f"Testing RAG with message: {message.content}")
        
        # Use the existing agent instance and chat_with_memory method
        result = await agent.chat_with_memory([], message.content)
        
        response_message = result[-1].content if result else "No response generated"
        
        return BaseResponse(
            statusCode=status.HTTP_200_OK,
            message="Test RAG completed",
            data={
                "response": response_message,
                "input": message.content
            }
        )
        
    except Exception as e:
        logger.error(f"Error in test RAG: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail=f"Test failed: {str(e)}"
        )


@router.get("/list-folders")
async def list_folders():
    """
    Get list of available folders/departments for chat scope selection
    This scans the actual data directory recursively to get all folders including nested ones
    
    Returns:
        List of folder names (strings only), including nested paths like "phongdaotao/daihoc"
    """
    try:
        # Get the data directory path - go up from src/backend/api to chatbot_agent root
        current_file = os.path.abspath(__file__)
        # From chat.py -> api -> backend -> src -> chatbot_agent
        chatbot_agent_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(current_file))))
        data_dir = os.path.join(chatbot_agent_root, 'data')
        
        logger.info(f"Scanning data directory: {data_dir}")
        logger.info(f"Data directory exists: {os.path.exists(data_dir)}")
        
        folders = []  # Start with empty list
        
        # Recursive function to scan all subfolders
        def scan_folders(directory, parent_path=""):
            folder_list = []
            if not os.path.exists(directory):
                logger.warning(f"Directory does not exist: {directory}")
                return folder_list
            
            try:
                items = os.listdir(directory)
                logger.info(f"Items in {directory}: {items}")
            except Exception as e:
                logger.error(f"Error listing directory {directory}: {e}")
                return folder_list
                
            for item in items:
                item_path = os.path.join(directory, item)
                # Only include directories, exclude files and hidden folders
                if os.path.isdir(item_path) and not item.startswith('.') and item != "__pycache__":
                    folder_name = item
                    if parent_path:
                        folder_name = f"{parent_path}/{item}"
                    logger.info(f"Found folder: {folder_name}")
                    folder_list.append(folder_name)
                    # Recursively scan subfolders
                    folder_list.extend(scan_folders(item_path, folder_name))
            return folder_list
        
        # Get all folders including subfolders
        folders.extend(scan_folders(data_dir))
        
        # Always include "default" at the beginning if not already present
        if "default" not in folders:
            folders.insert(0, "default")
        else:
            # Move "default" to the beginning if it exists
            folders.remove("default")
            folders.insert(0, "default")
        
        # Sort folders alphabetically
        folders.sort()
        
        logger.info(f"Found {len(folders)} folders in data directory: {folders}")
        
        return {
            "success": True,
            "folders": folders,  # This includes nested paths like "phongdaotao/daihoc"
            "count": len(folders)
        }
    except Exception as e:
        logger.error(f"Error getting folders: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to get folders: {str(e)}"
        )
