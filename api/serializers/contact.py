from rest_framework import serializers
from core.models import ContactMessage


class ContactMessageSerializer(serializers.ModelSerializer):
    """Serializer for Contact Message"""
    
    class Meta:
        model = ContactMessage
        fields = ['id', 'full_name', 'email', 'phone', 'message', 'project_title', 
                  'attachment_path', 'status', 'created_at']
        read_only_fields = ['id', 'status', 'created_at']

